"""Screen original-speed excerpts before editorial review. All media stays on the Mac."""

from __future__ import annotations

import contextlib
import fcntl
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import uuid
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np

from final_cut import media
from final_cut.plan import Clip, Shot, timeline

if TYPE_CHECKING:
    from final_cut.editor import Editor

FCPTOOL = Path("/Applications/Final Cut Pro.app/Contents/MacOS/fcptool")


def remaining_ranges(shot: Shot, excluded: list[tuple[int, int]]) -> list[Shot]:
    first = shot.first
    result = []
    for start, end in sorted(excluded):
        start = min(shot.end, max(shot.first, start))
        if start > first:
            result.append(Shot(clip=shot.clip, first=first, end=start))
        first = max(first, end)
    if first < shot.end:
        result.append(Shot(clip=shot.clip, first=first, end=shot.end))
    return result


def stable_export_ranges(
    export: Path, project: str, proxy: Path, shot: Shot, fps: Fraction
) -> list[Shot]:
    """Read positive shake evidence only. An empty export cannot certify stability."""
    with export.open("rb") as stream:
        data = stream.read(2_000_001)
    if len(data) > 2_000_000:
        raise ValueError("Oversized stabilization export.")
    root = ET.fromstring(data)
    projects = [p for p in root.iter("project") if p.get("name") == project]
    if len(projects) != 1:
        raise ValueError("Unexpected stabilization project.")
    nodes = projects[0].findall("./sequence/spine/*")
    if len(nodes) != 1 or nodes[0].tag != "asset-clip":
        raise ValueError("Unexpected stabilization timeline.")
    node = nodes[0]
    assets = [a for a in root.findall("./resources/asset") if a.get("id") == node.get("ref")]
    if len(assets) != 1 or not any(
        rep.get("src") == proxy.as_uri() for rep in assets[0].findall("media-rep")
    ):
        raise ValueError("Unexpected stabilization source.")
    start = Fraction(node.get("start", "0s").removesuffix("s"))
    if (
        start != 0
        or Fraction(node.attrib["duration"].removesuffix("s")) * fps != shot.end - shot.first
    ):
        raise ValueError("Unexpected stabilization range.")
    # A library export can carry analysis on either the browser clip or the timeline clip.
    excluded = []
    for clip in root.iter("asset-clip"):
        if clip.get("ref") != node.get("ref"):
            continue
        for marker in clip.findall("analysis-marker"):
            if marker.find("stabilization-type[@value='excessiveShake']") is None:
                continue
            when = Fraction(marker.attrib["start"].removesuffix("s"))
            duration = Fraction(marker.attrib["duration"].removesuffix("s"))
            if duration <= 0:
                raise ValueError("Invalid stabilization marker.")
            excluded.append(
                (
                    shot.first + math.floor(when * fps),
                    shot.first + math.ceil((when + duration) * fps),
                )
            )
    return remaining_ranges(shot, excluded)


@dataclass
class NativeSession:
    """An unavailable Mac control needs only one attempt per queue job."""

    unavailable: str | None = None


def final_cut_ranges(
    work: Path,
    proxy: Path,
    clip: Clip,
    shot: Shot,
    session: NativeSession,
    *,
    lock_fds: tuple[int, ...] = (),
) -> list[Shot]:
    # The proxy is generated on the source's edit grid, zero-based and without source timecode.
    version = uuid.uuid4().hex
    sample = f"Veetbot sample {version}"
    named_proxy = work / (sample + ".mp4")
    os.link(proxy, named_proxy)
    local = clip.model_copy(
        update={
            "origin": 0,
            "frames": shot.end - shot.first,
            "working_file": str(named_proxy),
            "name": sample,
            "height": 360,
            "width": max(2, round(clip.width / clip.height * 180) * 2),
        }
    )
    library = work / "Shake.fcpbundle"
    project = f"Veetbot cut {version}"
    item = Shot(clip=clip.id, first=0, end=local.frames)
    root = ET.fromstring(timeline(version, [item], {clip.id: local}, work, library))
    node = root.find("./project/sequence/spine/asset-clip")
    assert node is not None
    node.set("name", sample)
    ET.SubElement(node, "adjust-stabilization", enabled="1", type="automatic")
    document = work / "analysis.fcpxml"
    ET.ElementTree(root).write(document, encoding="utf-8", xml_declaration=True)
    try:
        # Avoid a developer tools installation dialog on machines without a Swift toolchain.
        media.run(["/usr/bin/xcode-select", "-p"], timeout=5)
        # The guardian owns this scratch directory until its GUI instance has exited.
        status = subprocess.run(
            [
                "/usr/bin/swift",
                str(Path(__file__).with_name("analyze_shake.swift")),
                sys.executable,
                str(document),
                project,
                str(library),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=media.environment(),
            pass_fds=lock_fds,
            timeout=145,
            check=True,
        ).stdout
    except (ValueError, OSError, subprocess.SubprocessError):
        session.unavailable = "local_motion_control_unavailable"
        raise
    outcome = status.strip().decode("ascii", errors="replace")
    if outcome != "complete":
        reason = (
            outcome
            if outcome
            in {
                "accessibility",
                "launch",
                "document",
                "cleanup",
                "dialog",
                "timeline",
                "selection",
                "inspector",
                "analysis",
                "close",
            }
            else "control"
        )
        session.unavailable = f"local_motion_{reason}_unconfirmed"
        raise ValueError("Final Cut did not confirm the analysis.")
    export = work / "result.fcpxmld"
    try:
        media.run(
            [str(FCPTOOL), "xml", "export", str(library), "--output", str(export)], timeout=45
        )
        return stable_export_ranges(
            export / "Info.fcpxml", project, named_proxy, shot, Fraction(clip.fps)
        )
    except (OSError, ValueError, KeyError, ZeroDivisionError, ET.ParseError):
        session.unavailable = "local_motion_export_unavailable"
        raise


def guarded_ranges(
    state: Path, proxy: Path, clip: Clip, shot: Shot, session: NativeSession
) -> list[Shot]:
    """Let the private GUI finish closing even if this job times out or the worker exits."""
    command = [sys.executable, "-m", "final_cut.stability"]
    with (
        (state / "native-stability.lock").open("a+b") as lease,
        tempfile.TemporaryFile() as request,
        tempfile.TemporaryFile() as reply,
    ):
        try:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            session.unavailable = "local_motion_control_busy"
            raise ValueError("An earlier private analysis is still closing.") from None
        request.write(
            json.dumps(
                [str(state), str(proxy), clip.model_dump(), shot.model_dump(), lease.fileno()]
            ).encode()
        )
        request.seek(0)
        # Run the same installed worker code, including a source checkout on development Macs.
        env = {**media.environment(), "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
        timeout = min(180, media.media_time_left() or 180)
        child = subprocess.Popen(
            command,
            stdin=request,
            stdout=reply,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            pass_fds=(lease.fileno(),),
            env=env,
        )
        try:
            child.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            threading.Thread(target=child.wait, daemon=True).start()
            session.unavailable = "local_motion_control_unavailable"
            raise ValueError("Final Cut analysis timed out.") from None
        reply.seek(0)
        result = json.load(reply)
    session.unavailable = result["unavailable"]
    if result["ranges"] is None:
        raise ValueError("Final Cut analysis was unavailable.")
    return [Shot.model_validate(value) for value in result["ranges"]]


def clear_native_scratch(scratch: Path) -> None:
    """Called while holding the native lease. Retain scratch if ownership is unconfirmed."""
    owner = scratch / "owner.json"
    if owner.exists():
        media.run(["/usr/bin/xcode-select", "-p"], timeout=5)
        status = media.run(
            [
                "/usr/bin/swift",
                str(Path(__file__).with_name("analyze_shake.swift")),
                "--recover",
                str(owner),
            ],
            timeout=20,
        )
        if status.strip() != b"closed" or owner.exists():
            raise ValueError("Previous native analysis is still closing.")
    if scratch.exists():
        shutil.rmtree(scratch)


@contextlib.contextmanager
def analysis_idle(state: Path, timeout_message: str) -> Iterator[int]:
    """Exclude new private Final Cut instances until the caller releases the handoff."""
    with (
        media.reply_budget(timeout_message, seconds=210),
        (state / "native-stability.lock").open("a+b") as lease,
    ):
        media.acquire_lock(lease, fcntl.LOCK_EX)
        clear_native_scratch(state / "native-stability-work")
        yield lease.fileno()


def cleanup_analysis(state: Path) -> None:
    with analysis_idle(
        state, "Private analysis is still active. Retry cleanup before downgrading."
    ):
        pass


def _guard() -> None:
    state, path, source, interval, lease = json.load(sys.stdin)
    proxy = Path(path)
    session = NativeSession()
    ranges = None
    scratch = Path(state) / "native-stability-work"
    owner = scratch / "owner.json"
    try:
        session.unavailable = "local_motion_cleanup_unconfirmed"
        clear_native_scratch(scratch)
        session.unavailable = None
        scratch.mkdir(mode=0o700)
        ranges = [
            s.model_dump()
            for s in final_cut_ranges(
                scratch,
                proxy,
                Clip.model_validate(source),
                Shot.model_validate(interval),
                session,
                lock_fds=(lease,),
            )
        ]
    except (
        OSError,
        ValueError,
        KeyError,
        ZeroDivisionError,
        ET.ParseError,
        subprocess.SubprocessError,
    ):
        session.unavailable = session.unavailable or "local_motion_export_unavailable"
    finally:
        if scratch.exists() and not owner.exists():
            shutil.rmtree(scratch)
    print(json.dumps({"ranges": ranges, "unavailable": session.unavailable}))


def picture_ranges(proxy: Path, shot: Shot, fps: Fraction) -> list[Shot]:
    """Track background motion across four image regions."""
    hz = min(fps, Fraction(20))
    expected = (shot.end - shot.first) * hz / fps
    raw = media.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-xerror",
            "-i",
            str(proxy),
            "-an",
            "-vf",
            f"fps={hz}:round=up,scale=160:96:flags=area,format=gray",
            "-threads",
            "1",
            "-f",
            "rawvideo",
            "-frames:v",
            str(math.ceil(expected) + 1),
            "pipe:1",
        ]
    )
    frames = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 96, 160)
    if not len(frames) or abs(len(frames) - expected) >= 1:
        raise ValueError("Incomplete stability decode.")
    if len(frames) < 2:
        return []
    # Spatially separated crops limit the influence of a subject moving across the center.
    window = np.outer(np.hanning(64), np.hanning(64))
    tiles = np.stack([frames[:, y : y + 64, x : x + 64] for y in (0, 32) for x in (0, 96)], axis=1)
    spectra = np.fft.rfft2((tiles - tiles.mean(axis=(-1, -2), keepdims=True)) * window)
    cross = spectra[1:] * spectra[:-1].conj()
    corr = np.fft.irfft2(cross / np.maximum(abs(cross), 1e-8), s=(64, 64), axes=(-2, -1))
    flat = corr.reshape((len(frames) - 1, 4, 4096))
    peaks = flat.argmax(axis=2)
    shifts = np.stack((peaks % 64, peaks // 64), axis=2)
    shifts = ((shifts + 32) % 64 - 32) / np.array([160, 96])
    confidence = flat.max(axis=2)
    excluded = []
    last = None
    for i, (vectors, scores) in enumerate(zip(shifts, confidence, strict=True), 1):
        good = vectors[scores >= 0.15]
        displacement = np.median(good, axis=0) if len(good) >= 2 else None
        if displacement is None:
            # Very low texture can be genuinely static. Moving, untrackable frames are uncertain.
            bad = np.abs(frames[i].astype(float) - frames[i - 1]).mean() > 3.0
        else:
            # Speeds are fractions of the image per second. A smooth pan has little acceleration.
            speed = float(hz) * np.linalg.norm(displacement)
            spread = float(hz) * np.median(np.linalg.norm(good - displacement, axis=1))
            jump = 0 if last is None else float(hz) * np.linalg.norm(displacement - last)
            bad = speed > 0.72 or jump > 0.30 or spread > 0.42
        if bad:
            # Leave room on either side of the unstable frame pair for the camera to settle.
            excluded.append(
                (
                    shot.first + math.floor(((i - 1) / hz - Fraction(1, 5)) * fps),
                    shot.first + math.ceil((i / hz + Fraction(1, 5)) * fps),
                )
            )
        last = displacement
    return remaining_ranges(shot, excluded)


def screen(
    editor: Editor, grant: str, shot: Shot, session: NativeSession
) -> tuple[list[Shot], str]:
    clip = editor.clips(grant)[shot.clip]
    fps = Fraction(clip.fps)
    cached = editor.excerpt_directory(grant, shot, analyze=True) / "excerpt.mp4"
    if not cached.is_file():
        editor.excerpt(grant, shot, analyze=False)
        cached = editor.excerpt_directory(grant, shot, analyze=False) / "excerpt.mp4"
    native = [shot]
    method = session.unavailable or "local_motion"
    if session.unavailable is None and FCPTOOL.is_file():
        try:
            native = guarded_ranges(editor.state, cached, clip, shot, session)
            method = (
                "final_cut_tags_and_local_motion" if native != [shot] else "local_motion_no_tags"
            )
        except (OSError, ValueError, KeyError, ZeroDivisionError, ET.ParseError):
            session.unavailable = session.unavailable or "local_motion_export_unavailable"
            method = session.unavailable
    editor.active(grant)
    local = picture_ranges(cached, shot, fps)
    editor.active(grant)
    good = []
    for a in native:
        for b in local:
            start, end = max(a.first, b.first), min(a.end, b.end)
            if end - start >= min(shot.end - shot.first, math.ceil(fps)):
                good.append(Shot(clip=shot.clip, first=start, end=end))
    return good, method


def contains(ranges: list[Shot], shot: Shot) -> bool:
    return any(s.clip == shot.clip and s.first <= shot.first and shot.end <= s.end for s in ranges)


def check_revision(
    editor: Editor, grant: str, shots: list[Shot], parent: list[Shot], clips: dict[str, Clip]
) -> None:
    session = NativeSession()
    for shot in shots:
        missing = remaining_ranges(shot, [(s.first, s.end) for s in parent if s.clip == shot.clip])
        fps = Fraction(clips[shot.clip].fps)
        step = max(1, int(fps * 8))
        for gap in missing:
            for first in range(gap.first, gap.end, step):
                last = min(gap.end, first + step)
                piece = Shot(clip=shot.clip, first=first, end=last)
                # Include checked neighbors so the analysis can measure motion at each join.
                analysis = Shot(
                    clip=shot.clip,
                    first=max(shot.first, first - math.ceil(fps)),
                    end=min(shot.end, last + math.ceil(fps)),
                )
                usable, _ = screen(editor, grant, analysis, session)
                if not contains(usable, piece):
                    raise ValueError(
                        "The requested revision includes unstable or unverified footage."
                    )


if __name__ == "__main__":
    _guard()
