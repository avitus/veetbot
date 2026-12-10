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
from urllib.parse import unquote, urlsplit

import numpy as np

from final_cut import media
from final_cut.plan import Clip, Shot, timeline
from task_library.video import Samples, Span, analyze, append_span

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


def _matches_proxy(uri: str, proxy: Path) -> bool:
    # Final Cut can export /var for a library opened through macOS's /private/var.
    location = urlsplit(uri)
    if (
        location.scheme != "file"
        or location.netloc not in {"", "localhost"}
        or location.query
        or location.fragment
    ):
        return False
    path = Path(unquote(location.path))
    if not path.is_absolute() or path.name != proxy.name:
        return False
    try:
        return path == proxy or path.parent.samefile(proxy.parent)
    except OSError:
        return False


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
    if len(nodes) != 1 or nodes[0].tag not in {"asset-clip", "clip"}:
        raise ValueError("Unexpected stabilization timeline.")
    node = nodes[0]
    # Final Cut rewrites an A/V asset with stabilization as clip > video > audio.
    # Only accept a single picture on the original zero-based, unretimed grid.
    picture = node if node.tag == "asset-clip" else node.find("video")
    if picture is None or not picture.get("ref"):
        raise ValueError("Unexpected stabilization picture.")
    reference = picture.attrib["ref"]
    for component in node.iter():
        if component is node or component is picture:
            if (
                component.get("enabled", "1") != "1"
                or Fraction(component.get("start", "0s").removesuffix("s")) != 0
                or Fraction(component.get("offset", "0s").removesuffix("s")) != 0
                or Fraction(component.attrib["duration"].removesuffix("s")) * fps
                != shot.end - shot.first
            ):
                raise ValueError("Unexpected stabilization range.")
        elif component.tag in {
            "timeMap",
            "clip",
            "asset-clip",
            "ref-clip",
            "mc-clip",
            "sync-clip",
            "video",
            "spine",
            "gap",
            "transition",
            "title",
        }:
            raise ValueError("Unexpected stabilization timeline.")
    assets = [a for a in root.findall("./resources/asset") if a.get("id") == reference]
    if len(assets) != 1 or not any(
        _matches_proxy(rep.get("src", ""), proxy)
        for rep in assets[0].findall("media-rep[@kind='original-media']")
    ):
        raise ValueError("Unexpected stabilization source.")
    # Browser asset markers and the verified picture and wrapper use proxy-local time.
    owners = {node, picture}
    owners.update(item for item in root.iter("asset-clip") if item.get("ref") == reference)
    excluded = []
    for clip in owners:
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
    partial: bool = False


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
    library = work / f"Veetbot shake {version}.fcpbundle"
    project = f"Veetbot cut {version}"
    item = Shot(clip=clip.id, first=0, end=local.frames)
    root = ET.fromstring(timeline(version, [item], {clip.id: local}, work, library))
    node = root.find("./project/sequence/spine/asset-clip")
    assert node is not None
    node.set("name", sample)
    ET.SubElement(node, "adjust-stabilization", enabled="1", type="automatic")
    # Name the browser event as well as the project so the private instance can
    # reveal the imported project when it starts with an empty browser.
    imported_project = root.find("./project")
    assert imported_project is not None
    root.remove(imported_project)
    ET.SubElement(root, "event", name=f"Veetbot event {version}").append(imported_project)
    document = work / "analysis.fcpxml"
    ET.ElementTree(root).write(document, encoding="utf-8", xml_declaration=True)
    try:
        media.run([str(FCPTOOL), "xml", "import", str(document), "--new", str(library)], timeout=30)
    except (ValueError, OSError, subprocess.SubprocessError):
        session.unavailable = "local_motion_import_unavailable"
        raise
    try:
        # Avoid a developer tools installation dialog on machines without a Swift toolchain.
        media.run(["/usr/bin/xcode-select", "-p"], timeout=5)
        # The guardian owns this scratch directory until its GUI instance has exited.
        status = subprocess.run(
            [
                "/usr/bin/swift",
                str(Path(__file__).with_name("analyze_shake.swift")),
                sys.executable,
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
    # Quiet analysis files are only a completion hint. A closed library can
    # already contain positive tags when that hint times out.
    recovered = outcome.startswith("recovered:")
    outcome = outcome.removeprefix("recovered:")
    session.partial = recovered or outcome == "analysis"
    if (work / "owner.json").exists():
        outcome = "cleanup"
    if outcome not in {"analysis", "complete"}:
        reason = (
            outcome
            if outcome
            in {
                "accessibility",
                "launch",
                "document",
                "automation",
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
        good = stable_export_ranges(
            export / "Info.fcpxml", project, named_proxy, shot, Fraction(clip.fps)
        )
    except (OSError, ValueError, KeyError, ZeroDivisionError, ET.ParseError):
        session.unavailable = "local_motion_export_unavailable"
        raise
    return good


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
        # Recovery (25s), import (30s), toolchain (5s), UI (145s), export (45s)
        # and interpreter startup all share the caller's remaining reply window.
        timeout = min(260, media.media_time_left() or 260)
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
    session.partial = result["partial"]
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
    print(
        json.dumps(
            {"ranges": ranges, "unavailable": session.unavailable, "partial": session.partial}
        )
    )


def picture_spans(proxy: Path, shot: Shot, fps: Fraction) -> list[Span]:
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
    return analyze("video.camera_stability", Samples(frames, shot.first, shot.end, fps, hz))


def screen_spans(
    editor: Editor, grant: str, shot: Shot, clip: Clip, session: NativeSession
) -> tuple[list[Span], str]:
    cached = editor.excerpt_directory(grant, shot, analyze=True) / "excerpt.mp4"
    if not cached.is_file():
        editor.excerpt(grant, shot, analyze=False)
        cached = editor.excerpt_directory(grant, shot, analyze=False) / "excerpt.mp4"
    spans, method, _ = assess_preview(editor, grant, shot, clip, session, cached)
    return spans, method


def assess_preview(
    editor: Editor,
    grant: str,
    shot: Shot,
    clip: Clip,
    session: NativeSession,
    cached: Path,
    local: list[Span] | None = None,
) -> tuple[list[Span], str, list[Span]]:
    native = [shot]
    method = session.unavailable or "local_motion"
    if session.unavailable is None and FCPTOOL.is_file():
        try:
            native = guarded_ranges(editor.state, cached, clip, shot, session)
            if contains(native, shot):
                method = (
                    "local_motion_analysis_unconfirmed"
                    if session.partial
                    else "final_cut_no_tags_and_local_motion"
                )
            elif session.partial:
                method = "final_cut_partial_tags_and_local_motion"
            else:
                method = "final_cut_tags_and_local_motion"
        except (OSError, ValueError, KeyError, ZeroDivisionError, ET.ParseError):
            session.unavailable = session.unavailable or "local_motion_export_unavailable"
            method = session.unavailable
    editor.active(grant)
    if local is None:
        local = picture_spans(cached, shot, Fraction(clip.fps))
    editor.active(grant)
    spans: list[Span] = []
    cursor = shot.first
    for interval in native:
        append_span(spans, cursor, interval.first, "excluded")
        for span in local:
            append_span(
                spans, max(interval.first, span.first), min(interval.end, span.end), span.state
            )
        cursor = interval.end
    append_span(spans, cursor, shot.end, "excluded")
    return spans, method, local


def screen(
    editor: Editor, grant: str, shot: Shot, session: NativeSession
) -> tuple[list[Shot], str]:
    clip = editor.clips(grant)[shot.clip]
    spans, method = screen_spans(editor, grant, shot, clip, session)
    minimum = min(shot.end - shot.first, math.ceil(Fraction(clip.fps)))
    return [
        Shot(clip=shot.clip, first=s.first, end=s.end)
        for s in spans
        if s.state == "usable" and s.end - s.first >= minimum
    ], method


def contains(ranges: list[Shot], shot: Shot) -> bool:
    return any(s.clip == shot.clip and s.first <= shot.first and shot.end <= s.end for s in ranges)


def check_revision(
    editor: Editor,
    grant: str,
    shots: list[Shot],
    parent: list[Shot],
    clips: dict[str, Clip],
    *,
    focus: bool = False,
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

                if focus:
                    from final_cut.video_tasks import focus_ranges

                    spans, _ = focus_ranges(editor, grant, analysis)
                    if any(
                        s.state == "excluded" and s.first < piece.end and s.end > piece.first
                        for s in spans
                    ):
                        raise ValueError("The requested revision includes out-of-focus footage.")


if __name__ == "__main__":
    _guard()
