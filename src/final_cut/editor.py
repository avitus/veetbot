"""Private, revocable Mac session. All paths originate in a local owner selection."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import math
import os
import stat
import subprocess
import tempfile
import time
import uuid
import xml.etree.ElementTree as ET
from _thread import LockType
from collections import Counter
from collections.abc import Callable, Iterator
from fractions import Fraction
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from final_cut import media
from final_cut.coverage import FolderCoverage
from final_cut.plan import Change, Clip, Handle, Shot, revised, timeline, validate
from final_cut.progress import quantity
from final_cut.recovery import link_before_publication

DTD = Path(
    "/Applications/Final Cut Pro.app/Contents/Frameworks/Interchange.framework/"
    "Versions/A/Resources/FCPXMLv1_10.dtd"
)


# Keep completed inspection evidence usable while bounding automatic local work.
REVIEW_CACHE_BYTES = 8 * 1024**3
REVIEW_CACHE_RANGES = 2048
# One 512 KiB coverage sheet per clip, up to 512 MiB per snapshot.
MAX_FOLDER_CLIPS = 1024


class FolderSelectionPendingError(ValueError):
    """A picker is temporarily fencing the previous folder grant."""


class ReelSelectionPendingError(FolderSelectionPendingError):
    """An earlier queued job can resume when a reel's temporary picker releases the grant."""


class FolderTooLargeError(ValueError):
    def __init__(self) -> None:
        super().__init__(f"Select a folder with at most {MAX_FOLDER_CLIPS} clips.")


class InventoryTimeoutError(ValueError):
    def __init__(self, inspected: int, advanced: bool) -> None:
        super().__init__(media.INVENTORY_TIMEOUT)
        self.inspected = inspected
        self.advanced = advanced


def review_size(directory: Path) -> int:
    return sum(entry.stat(follow_symlinks=False).st_size for entry in directory.iterdir())


def check_review_capacity(project: Path, addition: int = 1) -> None:
    size = 0
    count = 0
    for entry in project.iterdir():
        if len(entry.name) == 32 and (entry / "excerpt.mp4").is_file():
            count += 1
            size += review_size(entry)
    if count >= REVIEW_CACHE_RANGES or size + addition > REVIEW_CACHE_BYTES:
        raise ValueError(
            "The local review cache for this selection is full. Use the reviewed ranges "
            "or select a smaller folder for a new review."
        )


def check_deadline(deadline: float | None) -> None:
    if deadline is not None and time.monotonic() >= deadline:
        raise TimeoutError("Folder selection expired.")


def write_json(
    path: Path,
    value: Any,
    *,
    deadline: float | None = None,
    recovery: tuple[str, str] | None = None,
) -> None:
    with contextlib.ExitStack() as cleanup:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as output:
            cleanup.callback(Path(output.name).unlink, missing_ok=True)
            output.write(json.dumps(value, sort_keys=True).encode())
            output.flush()
            os.fsync(output.fileno())
        check_deadline(deadline)
        if recovery is not None:
            link_before_publication(*recovery, Path(output.name))
        os.replace(output.name, path)


def movie_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            media.media_time_left()
            digest.update(chunk)
    return digest.hexdigest()


def preview_verified(directory: Path) -> bool:
    try:
        expected = json.loads((directory / "verified.json").read_bytes())
        if not isinstance(expected, str):
            return False
    except (FileNotFoundError, ValueError):
        return False
    try:
        return movie_digest(directory / "preview.mp4") == expected
    except FileNotFoundError:
        return False


def compare_export(
    path: Path, shots: list[Shot], clips: dict[str, Clip], folder: Path, version: str, library: Path
) -> None:
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("Select a regular Final Cut XML export.")
        data = stream.read(8_000_001)
    if len(data) > 8_000_000:
        raise ValueError("Select a Final Cut XML export of at most 8 MB.")
    root = ET.fromstring(data)
    projects = [
        p
        for lib in root.findall("library")
        if lib.get("location", "").rstrip("/") == library.as_uri()
        for p in lib.iter("project")
        if p.get("name") == f"Veetbot cut {version}" and p.get("uid")
    ]
    if not projects or not library.is_dir():
        raise ValueError("Choose the project's re-export from its versioned Final Cut library.")
    if len(projects) != 1:
        raise ValueError("Select the XML exported from this exact revised project.")
    seq = projects[0].find("sequence")
    if seq is None:
        raise ValueError("Export contains no project sequence.")
    assets = {a.attrib["id"]: a for a in root.findall("./resources/asset")}
    fps = validate(shots, clips)
    formats = {f.attrib["id"]: f for f in root.findall("./resources/format")}
    fmt = formats.get(seq.get("format", ""))
    if fmt is None or Fraction(fmt.get("frameDuration", "0s").removesuffix("s")) != 1 / fps:
        raise ValueError("Round trip changed the sequence frame rate.")
    offset = 0
    nodes = seq.findall("./spine/*")
    if len(shots) != len(nodes):
        raise ValueError("Round trip changed the number of shots.")
    for s, node in zip(shots, nodes, strict=True):
        asset = assets.get(node.get("ref", ""))
        if node.tag != "asset-clip" or asset is None:
            raise ValueError("Unsupported or offline timeline item.")
        rep = asset.find("media-rep[@kind='original-media']")
        if rep is None:
            rep = asset.find("media-rep")
        url = urlsplit(rep.get("src", "") if rep is not None else "")
        c = clips[s.clip]
        original = folder / c.name
        linked = Path(unquote(url.path))
        info = original.lstat()
        if (
            url.scheme != "file"
            or url.netloc not in ("", "localhost")
            or linked != c.media_path(folder)
            or not stat.S_ISREG(info.st_mode)
            or media.fingerprint(info) != c.fingerprint
            or (c.source_ctime_ns is not None and info.st_ctime_ns != c.source_ctime_ns)
        ):
            raise ValueError("Final Cut export does not resolve to the selected original.")
        if c.working_file:
            media.copy_fingerprint(c, linked)
        for attr, expected in (
            ("offset", offset),
            ("start", c.origin + s.first),
            ("duration", s.end - s.first),
        ):
            if Fraction(node.get(attr, "0s").removesuffix("s")) * fps != expected:
                raise ValueError(f"Round trip changed a shot's {attr}.")
        offset += s.end - s.first
    if Fraction(seq.attrib["duration"].removesuffix("s")) * fps != offset:
        raise ValueError("Round trip changed the sequence duration.")


def balance_ending(shots: list[Shot], reviewed: Shot, fps: Fraction) -> None:
    """Keep the target length without spending a few spare frames on a new shot."""
    if len(shots) < 2:
        return
    previous, last = shots[-2:]
    prior_length = previous.end - previous.first
    tail = last.end - last.first
    available = reviewed.end - reviewed.first
    minimum = round(fps)
    if tail >= minimum or available < minimum:
        return
    # Share the final pair's duration in proportion to their reviewed lengths.
    target = round(Fraction((prior_length + tail) * available, prior_length + available))
    transfer = min(
        max(minimum, target) - tail,
        prior_length - max(minimum, previous.fade_in + previous.fade_out),
        available - tail,
    )
    if tail + transfer < minimum:
        return
    end = last.end + transfer
    if any(s.clip == last.clip and s.first < end and last.first < s.end for s in shots[:-1]):
        return
    shots[-2] = previous.model_copy(update={"end": previous.end - transfer})
    length = end - last.first
    fade_in = min(reviewed.fade_in, length)
    shots[-1] = last.model_copy(
        update={
            "end": end,
            "fade_in": fade_in,
            "fade_out": min(reviewed.fade_out, length - fade_in),
        }
    )


class Editor:
    def __init__(self, state: Path, port: int, model: Path | None = None) -> None:
        self.state = state
        self.catalog_host: str | None = None
        self.port = port
        self.model = model
        self.coverage = FolderCoverage(self)
        state.mkdir(parents=True, exist_ok=True, mode=0o700)
        if state.is_symlink() or state.stat().st_uid != os.getuid() or state.stat().st_mode & 0o077:
            raise ValueError("Use a private state directory owned by this Mac account.")

    @contextlib.contextmanager
    def grant_lock(self, grant: str | None = None, *, exclusive: bool = False) -> Iterator[None]:
        """Serialize grant rotation against short publication and handoff steps."""
        with (self.state / "grant.lock").open("a+b") as lock:
            media.acquire_lock(lock, fcntl.LOCK_EX if grant is None or exclusive else fcntl.LOCK_SH)
            if grant is not None:
                self.active(grant)
            yield

    @contextlib.contextmanager
    def receipt_lock(self, grant: str) -> Iterator[None]:
        """A pending picker may expose its job receipt, even before it grants media access."""
        with self.grant_lock():
            pending, _ = self.pending_selection()
            if pending != grant and grant not in self.ended_tickets() and self.active() != grant:
                raise ValueError("Folder permission changed. Inspect the newly selected folder.")
            yield

    def revoke(self) -> None:
        with self.grant_lock():
            (self.state / "ended-selection.json").unlink(missing_ok=True)
            (self.state / "active.json").unlink(missing_ok=True)
            (self.state / "pending-selection.json").unlink(missing_ok=True)

    def pending_selection(self) -> tuple[str | None, bool]:
        """Read under the grant lock. Legacy strings can belong to manual or queued pickers."""
        try:
            record = json.loads((self.state / "pending-selection.json").read_bytes())
        except FileNotFoundError:
            return None, False
        if isinstance(record, str):
            return record, False
        return str(record["reel"]), True

    def recorded_grant(self) -> str | None:
        try:
            return str(json.loads((self.state / "active.json").read_bytes()))
        except FileNotFoundError:
            return None

    def ended_tickets(self) -> list[str]:
        """Receipt-only handles. Read and write under the grant lock."""
        try:
            record = json.loads((self.state / "ended-selection.json").read_bytes())
        except FileNotFoundError:
            return []
        if isinstance(record, str):
            return [record]
        return list(record["tickets"]) if record["scope"] == self.recorded_grant() else []

    def release_selection(self, ticket: str, *, receipt: bool) -> bool:
        """Under the grant lock, finish exactly this pending transition."""
        if self.pending_selection()[0] != ticket:
            return False
        if receipt:
            tickets = self.ended_tickets()
            if ticket not in tickets:
                tickets.append(ticket)
            # The queue retains 256 terminal receipts and up to 16 unfinished jobs.
            write_json(
                self.state / "ended-selection.json",
                {"scope": self.recorded_grant(), "tickets": tickets[-272:]},
            )
        (self.state / "pending-selection.json").unlink()
        return True

    def end_selection(self, ticket: str, *, receipt: bool = True) -> bool:
        with self.grant_lock():
            return self.release_selection(ticket, receipt=receipt)

    def begin_selection(self, ticket: str | None = None, *, reel: bool = False) -> str:
        ticket = ticket or uuid.uuid4().hex
        with self.grant_lock():
            if (self.state / ticket).exists():
                raise ValueError("This folder selection handle has already been used.")
            write_json(self.state / "pending-selection.json", {"reel": ticket} if reel else ticket)
        return ticket

    def select(
        self,
        folder: Path,
        share_notes: bool = False,
        *,
        ticket: str | None = None,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        folder = folder.resolve(strict=True)
        if self.state.resolve().is_relative_to(folder) or folder.is_relative_to(
            self.state.resolve()
        ):
            raise ValueError("Keep the selected source folder separate from editor outputs.")
        grant = ticket or uuid.uuid4().hex
        info = folder.stat()
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError("Select a directory.")
        with self.grant_lock():
            pending = self.state / "pending-selection.json"
            if ticket is not None and self.pending_selection()[0] != ticket:
                raise ValueError("Folder access changed. Ask to select the footage folder again.")
            check_deadline(deadline)
            ended = self.state / "ended-selection.json"
            if ended.exists() and isinstance(legacy := json.loads(ended.read_bytes()), str):
                # Scope the earlier single-ticket format before publishing a replacement grant.
                write_json(ended, {"scope": self.recorded_grant(), "tickets": [legacy]})
            project = self.state / grant
            project.mkdir(mode=0o700)
            write_json(
                project / "grant.json",
                {
                    "folder": str(folder),
                    "dev": info.st_dev,
                    "ino": info.st_ino,
                    "share_notes": share_notes,
                    "catalog_notes_host": self.catalog_host if share_notes else None,
                },
            )
            try:
                write_json(self.state / "active.json", grant, deadline=deadline)
            except TimeoutError:
                (project / "grant.json").unlink()
                project.rmdir()
                raise
            # Publishing active.json committed the choice. These files are already fenced by scope.
            with contextlib.suppress(OSError):
                ended.unlink(missing_ok=True)
            with contextlib.suppress(OSError):
                pending.unlink(missing_ok=True)
        return {"grant": grant, "share_notes": share_notes}

    def check_selection(self) -> None:
        pending, reel = self.pending_selection()
        if pending and self.recorded_grant() != pending:
            error = ReelSelectionPendingError if reel else FolderSelectionPendingError
            raise error("Folder selection is incomplete. Ask to select the footage folder again.")

    def active(self, grant: str | None = None) -> str:
        try:
            active = str(json.loads((self.state / "active.json").read_bytes()))
        except FileNotFoundError:
            raise ValueError(
                "Select a footage folder on the Mac. The previous grant may have been revoked."
            ) from None
        if grant is not None:
            self.check_selection()
        if grant is not None and grant != active:
            raise ValueError("Folder permission changed. Inspect the newly selected folder.")
        return active

    @contextlib.contextmanager
    def directory(self, grant: str) -> Iterator[tuple[int, Path]]:
        self.active(grant)
        cfg = json.loads((self.state / grant / "grant.json").read_bytes())
        folder = Path(cfg["folder"])
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(fd)
            if (info.st_dev, info.st_ino) != (cfg["dev"], cfg["ino"]):
                raise ValueError("The selected folder moved or was replaced. Select it again.")
            yield fd, folder
        finally:
            os.close(fd)

    def inventory(
        self, expected_grant: str | None = None, *, progress: Callable[[str], None] | None = None
    ) -> dict[str, Any]:
        self.check_selection()
        grant = self.active(expected_grant)
        project = self.state / grant
        timings = project / "native-timing-2.json"
        cached = json.loads(timings.read_bytes()) if timings.exists() else {}
        clips: dict[str, Clip] = {}
        deadline = time.monotonic() + 240
        skipped = 0

        def checkpoint_timeout(remaining_names: set[str]) -> InventoryTimeoutError:
            advanced = any(key not in cached for key in clips)
            if advanced:
                # A partial timing cache is safe to reuse by source generation. The edit
                # catalog and coverage only publish after a full walk of the selection.
                partial = {key: clip.model_dump() for key, clip in clips.items()}
                for key, row in cached.items():
                    if len(partial) >= MAX_FOLDER_CLIPS:
                        break
                    if row["name"] in remaining_names:
                        partial[key] = row
                with self.grant_lock(grant):
                    write_json(timings, partial)
            return InventoryTimeoutError(len(clips), advanced)

        with self.directory(grant) as (fd, _):
            names = sorted(
                name
                for name in os.listdir(fd)
                if not name.startswith(".")
                and Path(name).suffix.lower() in {".mov", ".mp4", ".m4v"}
            )
            for index, name in enumerate(names):
                if time.monotonic() >= deadline:
                    raise checkpoint_timeout(set(names[index:]))
                self.active(grant)
                if progress:
                    progress(
                        f"Scanning footage · file {index + 1} of {len(names)}, "
                        f"{quantity(len(clips), 'clip')} found"
                    )
                try:
                    info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                    if not stat.S_ISREG(info.st_mode):
                        continue
                    fingerprint = media.fingerprint(info)
                    generation = info.st_ctime_ns
                    key = media.clip_id(grant, name, f"generation-1/{fingerprint}/{generation}")
                    if key in cached:
                        c = Clip.model_validate(cached[key])
                    else:
                        c = media.inspect_clip(grant, fd, name, deadline=deadline)
                        with media.source(fd, name, fingerprint, generation):
                            c = c.model_copy(update={"id": key, "source_ctime_ns": generation})
                except TimeoutError as exc:
                    raise checkpoint_timeout(set(names[index:])) from exc
                except (ValueError, KeyError, OSError, ZeroDivisionError):
                    skipped += 1
                    continue
                if len(clips) >= MAX_FOLDER_CLIPS:
                    raise FolderTooLargeError()
                clips[c.id] = c
            if progress:
                progress(f"Scanning footage · {quantity(len(clips), 'clip')} found")
        # Give a folder a common editing grid, retaining native originals when possible.
        rates = Counter(c.fps for c in clips.values())
        rate = max(rates, key=lambda r: (rates[r], Fraction(r))) if rates else "30"
        current: dict[str, Clip] = {}
        for c in clips.values():
            if c.off_grid or c.fps != rate:
                cid = hashlib.sha256(f"conform-1/{c.id}/{rate}".encode()).hexdigest()[:32]
                duration = (
                    Fraction(c.source_duration) if c.source_duration else c.frames / Fraction(c.fps)
                )
                frames = math.ceil(duration * Fraction(rate))
                if not 0 < frames <= 1_000_000:
                    skipped += 1
                    continue
                c = c.model_copy(
                    update={
                        "id": cid,
                        "fps": rate,
                        "frames": frames,
                        "origin": 0,
                        "working_file": str(project / "edit-media" / cid / (cid + ".mov")),
                    }
                )
            current[c.id] = c
        # Preserve pinned timelines if the dominant rate changes when files are added.
        path = project / "clips-v3.json"
        old = self.clips(grant, allow_empty=True)
        sources = {(c.name, c.fingerprint): c.source_ctime_ns for c in clips.values()}
        history = {
            k: v
            for k, v in old.items()
            if (v.name, v.fingerprint) in sources
            and (v.source_ctime_ns is None or sources[v.name, v.fingerprint] == v.source_ctime_ns)
        }
        history.update(current)
        with self.grant_lock(grant):
            write_json(timings, {k: v.model_dump() for k, v in clips.items()})
            write_json(path, {k: v.model_dump() for k, v in history.items()})
        summary = {
            "grant": grant,
            "unsupported": skipped,
            "total": len(current),
            "validated_originals": sum(not c.off_grid for c in current.values()),
            "off_grid": sum(c.off_grid for c in current.values()),
            "local_edit_copies": sum(c.working_file is not None for c in current.values()),
        }
        if len(current) > 128:
            # Compact timing rows fit the socket and Chat's full tool-output capture.
            return {
                **summary,
                "fps": rate,
                "clip_fields": ["id", "frames", "source_start", "audio_channels"],
                "clips": [[c.id, c.frames, c.origin, c.channels] for c in current.values()],
            }
        return {
            **summary,
            "clips": [
                {
                    "id": c.id,
                    "fps": c.fps,
                    "frames": c.frames,
                    "source_start": c.origin,
                    "seconds": float(c.frames / Fraction(c.fps)),
                    "audio_channels": c.channels,
                }
                for c in current.values()
            ],
        }

    def clips(self, grant: str, *, allow_empty: bool = False) -> dict[str, Clip]:
        self.active(grant)
        for filename in ("clips-v3.json", "clips-v2.json", "clips.json"):
            path = self.state / grant / filename
            if path.exists():
                return {k: Clip.model_validate(v) for k, v in json.loads(path.read_bytes()).items()}
        if allow_empty:
            return {}
        raise ValueError("Inspect the selected folder first.")

    def url(self, grant: str, artifact: Path) -> str:
        return f"http://127.0.0.1:{self.port}/{grant}/{artifact.parent.name}/{artifact.name}"

    def excerpt_directory(self, grant: str, shot: Shot, analyze: bool) -> Path:
        cache_key = json.dumps(
            ["excerpt-1", shot.model_dump(), analyze, str(self.model)], sort_keys=True
        )
        return self.state / grant / hashlib.sha256(cache_key.encode()).hexdigest()[:32]

    def reviewed_clip_count(self, grant: str, current_ids: set[str]) -> int:
        reviewed = set()
        for path in (self.state / grant).glob("*/range.json"):
            try:
                with path.open("rb") as stream:
                    shot = Shot.model_validate_json(stream.read(2049))
            except (ValueError, FileNotFoundError):
                continue
            if (
                shot.clip in current_ids
                and path.parent == self.excerpt_directory(grant, shot, analyze=True)
                and (path.parent / "notes.json").is_file()
                and (path.parent / "excerpt.mp4").is_file()
            ):
                reviewed.add(shot.clip)
        return len(reviewed)

    def _write_excerpt(
        self, fd: int, c: Clip, shot: Shot, work: Path, *, analyze: bool, sheet: bool = True
    ) -> None:
        fps = Fraction(c.fps)
        with (
            media.inspection_clip(fd, c, shot, work) as (review_clip, local_shot),
            media.edit_source(fd, review_clip) as source,
        ):
            media.render(fd, [local_shot], {c.id: review_clip}, work / "excerpt.mp4", proxy=True)
            if sheet:
                media.sheet(
                    source.fileno(),
                    c,
                    local_shot.first,
                    local_shot.end,
                    work / "sheet.jpg",
                    shot.first - local_shot.first,
                )
        if analyze:
            from final_cut.observations import observations

            notes = observations(work, self.model, shot.first, fps, bool(c.channels))
            write_json(work / "notes.json", notes)
            write_json(work / "range.json", shot.model_dump())

    @contextlib.contextmanager
    def catalog_excerpt(self, grant: str, shot: Shot, *, analyze: bool) -> Iterator[Path]:
        """Use a reviewed excerpt or disposable scratch space for whole-folder analysis."""
        clip = self.clips(grant)[shot.clip]
        validate([shot], {clip.id: clip})
        with (
            self.directory(grant) as (fd, _),
            media.source(fd, clip.name, clip.fingerprint, clip.source_ctime_ns),
        ):
            for kind in (True,) if analyze else (True, False):
                cached = self.excerpt_directory(grant, shot, kind)
                required = "notes.json" if analyze else "excerpt.mp4"
                if (cached / required).is_file():
                    yield cached
                    return
            scratch = self.state / grant / "catalog-scratch"
            scratch.mkdir(exist_ok=True)
            with tempfile.TemporaryDirectory(dir=scratch) as tmp:
                work = Path(tmp)
                self._write_excerpt(fd, clip, shot, work, analyze=analyze, sheet=analyze)
                yield work

    @media.reply_budget(media.EXCERPT_TIMEOUT)
    def excerpt(self, grant: str, shot: Shot, analyze: bool) -> dict[str, Any]:
        clips = self.clips(grant)
        fps = validate([shot], clips)
        if shot.end - shot.first > fps * 15:
            raise ValueError("Select at most 15 seconds per excerpt.")
        c = clips[shot.clip]
        project = self.state / grant
        dest = self.excerpt_directory(grant, shot, analyze)
        with (
            self.directory(grant) as (fd, _),
            media.source(fd, c.name, c.fingerprint, c.source_ctime_ns),
        ):
            if not dest.exists():
                check_review_capacity(project)
                with tempfile.TemporaryDirectory(dir=project) as tmp:
                    work = Path(tmp)
                    self._write_excerpt(fd, c, shot, work, analyze=analyze)
                    with self.grant_lock(grant, exclusive=True):
                        if not dest.exists():
                            check_review_capacity(project, review_size(work))
                            media.media_time_left()
                            if analyze:
                                link_before_publication("excerpts", dest.name, work / "range.json")
                            work.rename(dest)
        self.active(grant)
        result: dict[str, Any] = {
            "excerpt": self.url(grant, dest / "excerpt.mp4"),
            "contact_sheet": self.url(grant, dest / "sheet.jpg"),
        }
        if analyze:
            result["evidence_id"] = dest.name
            if json.loads((project / "grant.json").read_bytes())["share_notes"]:
                result["observations"] = json.loads((dest / "notes.json").read_bytes())
            else:
                result["observations_status"] = "Local only. Use recommend to rank these ranges."
        return result

    def recommend(
        self,
        grant: str,
        evidence: list[str],
        seconds: int,
        brief: str = "",
        *,
        current_ids: set[str] | None = None,
        screened: tuple[Shot, ...] | None = None,
    ) -> dict[str, Any]:
        """Rank reviewed ranges locally; only validated frame selections leave the Mac."""
        from final_cut.observations import rank

        clips = self.clips(grant)
        if self.model is None or not self.model.is_dir():
            raise ValueError("Install the local audiovisual model.")
        ranges: list[Shot] = []
        reviews = []
        for key in dict.fromkeys(evidence):
            directory = self.state / grant / key
            if not (directory / "range.json").is_file():
                raise ValueError("Use evidence IDs returned by analyzed excerpts.")
            ranges.append(Shot.model_validate_json((directory / "range.json").read_bytes()))
            reviews.append(json.loads((directory / "notes.json").read_bytes()))
        if current_ids is not None and any(s.clip not in current_ids for s in ranges):
            raise ValueError("Inspect excerpts from the current source clips before ranking.")
        fps = validate(ranges, clips)
        remaining = round(seconds * fps)
        sweep = self.coverage.sweep
        if sweep:
            summary, pool, _ = sweep.snapshot()
            if summary["analyzed_ranges"] != summary["total_ranges"]:
                raise ValueError("Finish local motion and audio coverage before ranking.")
            from final_cut.motion import shortlist

            candidates = shortlist(pool)
            missing = [
                candidate
                for candidate in candidates
                if not any(
                    r.clip == candidate["clip"]
                    and r.first <= candidate["first"]
                    and r.end >= candidate["end"]
                    for r in (screened if screened is not None else ranges)
                )
            ]
            if missing:
                return {
                    "status": "candidate_review_required",
                    "ranges": missing,
                    "next_step": "Inspect these candidates with audio and analyze=true. "
                    "Retry failed excerpts and report any remaining gaps before ranking.",
                }
            summary["reviewed_candidates"] = len(candidates)
            summary["reviewed_excerpts"] = len(ranges)
            for review, measurement in zip(reviews, sweep.reasons(ranges), strict=True):
                review["motion_audio_measurement"] = measurement
        order = rank(self.model, reviews, ranges, remaining, brief)
        selected: list[Shot] = []
        editorial_reasons = []
        closing = order[-1][0] if screened is not None and len(order) > 1 else None
        reserved = 0
        if closing is not None:
            last = ranges[closing]
            reserved = min(last.end - last.first, remaining // 3)
        for index, editorial_reason in order:
            s = ranges[index]
            available = remaining if index == closing else remaining - reserved
            n = min(available, s.end - s.first)
            if n <= 0:
                continue
            if (
                closing is not None
                and index != closing
                and s.clip == ranges[closing].clip
                and s.first < ranges[closing].end
                and ranges[closing].first < s.first + n
            ):
                continue
            end = s.first + n
            if any(
                prior.clip == s.clip and prior.first < end and s.first < prior.end
                for prior in selected
            ):
                continue
            fade_in = min(s.fade_in, n)
            trimmed = Shot(
                clip=s.clip,
                first=s.first,
                end=end,
                gain_db=s.gain_db,
                fade_in=fade_in,
                fade_out=min(s.fade_out, n - fade_in),
            )
            selected.append(trimmed)
            editorial_reasons.append(editorial_reason)
            remaining -= n
            if not remaining:
                balance_ending(selected, s, fps)
                break
        reasons: list[dict[str, Any]] = [
            {
                "shot": i,
                "clip": shot.clip,
                "first": shot.first,
                "end": shot.end,
                "editorial_reason": reason,
            }
            for i, (shot, reason) in enumerate(zip(selected, editorial_reasons, strict=True), 1)
        ]
        self.active(grant)
        additional_candidates = []
        if sweep:
            if remaining:
                additional_candidates = shortlist(
                    pool, reviewed=screened if screened is not None else tuple(ranges)
                )
            measurements = sweep.reasons(selected)
            reasons = [
                {**row, **measurement}
                for row, measurement in zip(reasons, measurements, strict=True)
            ]
        with self.grant_lock(grant, exclusive=True):
            write_json(self.state / grant / "last-recommendation.json", reasons)
        return {
            "shots": [shot.model_dump() for shot in selected],
            "additional_frames_needed": remaining,
            "additional_candidates": additional_candidates,
            **({"motion_audio": summary} if sweep else {}),
            "shot_reasons": reasons,
            "next_step": "Explain each shot in timeline order, stating its local editorial reason "
            "and supporting measurements. Keep private notes on the Mac.",
        }

    @media.reply_budget(media.PREVIEW_TIMEOUT)
    def cut(
        self,
        grant: str,
        shots: list[Shot],
        parent: str | None = None,
        *,
        stability_checked: bool = False,
    ) -> dict[str, Any]:
        clips = self.clips(grant)
        fps = validate(shots, clips)
        project = self.state / grant
        from final_cut.video_tasks import revisions

        tasks = revisions() if stability_checked else {}
        if parent:
            previous = json.loads((project / parent / "plan.json").read_bytes())
            if previous.get("stability_checked"):
                from final_cut.stability import check_revision

                tasks = revisions() if previous.get("task_revisions") else {}
                reusable = previous["shots"] if tasks == previous.get("task_revisions", {}) else []
                check_revision(
                    self,
                    grant,
                    shots,
                    [Shot.model_validate(s) for s in reusable],
                    clips,
                    focus=bool(tasks),
                )
                stability_checked = True
        plan = {
            **({"task_revisions": tasks} if tasks else {}),
            **({"stability_checked": True} if stability_checked else {}),
            "schema": 2,
            "grant": grant,
            "parent": parent,
            "fps": str(fps),
            "shots": [s.model_dump() for s in shots],
        }
        while True:
            version = hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()[:32]
            dest = project / version
            if not dest.exists() or preview_verified(dest):
                break
            plan["replaces_damaged"] = version
        with self.directory(grant) as (fd, folder):
            used_ids = {s.clip for s in shots}
            for cid in used_ids:
                with media.edit_source(fd, clips[cid]):
                    pass
            if not dest.exists():
                with tempfile.TemporaryDirectory(dir=project) as tmp:
                    work = Path(tmp)
                    if (
                        parent is None
                        and self.coverage.sweep
                        and self.coverage.sweep.directory.parent == project
                    ):
                        reasons = self.coverage.sweep.reasons(shots)
                        saved = project / "last-recommendation.json"
                        recommended = json.loads(saved.read_bytes()) if saved.is_file() else []
                        for reason in reasons:
                            matching = next(
                                (
                                    r
                                    for r in recommended
                                    if r["clip"] == reason["clip"]
                                    and r["first"] <= reason["first"]
                                    and r["end"] >= reason["end"]
                                ),
                                None,
                            )
                            reason["editorial_reason"] = (
                                matching["editorial_reason"]
                                if matching
                                else "requested_timeline_range"
                            )
                        write_json(work / "shot-reasons.json", reasons)
                    write_json(work / "plan.json", plan)
                    (work / "timeline.fcpxml").write_bytes(
                        timeline(version, shots, clips, folder, dest / "Reel.fcpbundle")
                    )
                    media.run(
                        [
                            "/usr/bin/xmllint",
                            "--nonet",
                            "--noout",
                            "--dtdvalid",
                            DTD.as_uri(),
                            str(work / "timeline.fcpxml"),
                        ]
                    )
                    media.render(fd, shots, clips, work / "preview.mp4")
                    write_json(work / "verified.json", movie_digest(work / "preview.mp4"))
                    with self.grant_lock(grant):
                        for cid in used_ids:
                            clip = clips[cid]
                            with media.source(
                                fd, clip.name, clip.fingerprint, clip.source_ctime_ns
                            ):
                                pass
                        media.media_time_left()
                        work.rename(dest)
        return {
            "version": version,
            "parent": parent,
            "preview": self.url(grant, dest / "preview.mp4"),
            "timeline": self.url(grant, dest / "timeline.fcpxml"),
            "frames": sum(s.end - s.first for s in shots),
            "shots": plan["shots"],
            "timeline_written": True,
            **(
                {"shot_reasons": json.loads((dest / "shot-reasons.json").read_bytes())}
                if (dest / "shot-reasons.json").is_file()
                else {}
            ),
        }

    def plan(self, grant: str, version: Handle) -> list[Shot]:
        self.active(grant)
        path = self.state / grant / version / "plan.json"
        if not path.is_file():
            raise ValueError("Unknown cut version for this selection.")
        return [Shot.model_validate(s) for s in json.loads(path.read_bytes())["shots"]]

    def revise(self, grant: str, version: str, changes: list[Change]) -> dict[str, Any]:
        return self.cut(grant, revised(self.plan(grant, version), changes), version)

    def deliver(
        self, grant: str, version: str, *, media_lock: LockType | None = None
    ) -> dict[str, Any]:
        from final_cut.stability import analysis_idle

        if media_lock is not None and media_lock.locked():
            return media.editor_busy()
        shots = self.plan(grant, version)
        dest = self.state / grant / version
        preview = dest / "preview.mp4"
        movie = dest / "movie.mp4"
        # A replay only reads the existing import receipt. A new handoff must exclude the
        # private GUI until Launch Services has accepted the document for the editing app.
        handoff = (
            contextlib.nullcontext(None)
            if (dest / "import-requested").exists()
            else analysis_idle(self.state, "Final Cut analysis is still closing. Retry delivery.")
        )
        with handoff as lease, media.foreground_slot(media_lock) as acquired:
            if not acquired:
                return media.editor_busy()
            self.active(grant)
            if not preview_verified(dest):
                raise ValueError(
                    "The approved preview changed. Render the same edit "
                    "and approve its new preview."
                )
            with self.grant_lock(grant):
                with self.directory(grant) as (fd, _):
                    clips = self.clips(grant)
                    validate(shots, clips)
                    for cid in {shot.clip for shot in shots}:
                        c = clips[cid]
                        with media.source(fd, c.name, c.fingerprint, c.source_ctime_ns):
                            if c.working_file:
                                media.copy_fingerprint(c, Path(c.working_file))
                # The approved preview is already the full resolution, decoded-and-verified render.
                if not movie.exists():
                    os.link(preview, movie)
                if not movie.samefile(preview):
                    raise ValueError(
                        "The delivered file changed on disk. Check the existing movie."
                    )
                launch = self._start_import(dest, version, lease) if lease is not None else None

            # Revocation can proceed once the Open Document request has been handed to the OS.
            if launch is not None:
                try:
                    if launch.wait(timeout=10) != 0:
                        (dest / "launch-failed").touch()
                except subprocess.TimeoutExpired:
                    launch.kill()
                    launch.wait()
                    (dest / "launch-failed").touch()
        self.active(grant)
        status = "Unconfirmed. Export this project as XML from Final Cut, then reconcile."
        if (dest / "confirmed").exists():
            status = "confirmed"
        elif (dest / "launch-failed").exists():
            status = (
                "Unconfirmed. Final Cut launch failed. Check the version's library first. "
                "If the project is absent, manually open its timeline XML once."
            )
        return {
            "movie": self.url(grant, movie),
            "timeline": self.url(grant, dest / "timeline.fcpxml"),
            "movie_verified": True,
            "version": version,
            "timeline_written": True,
            "import": status,
        }

    @staticmethod
    def _start_import(dest: Path, version: str, lease: int) -> subprocess.Popen[bytes] | None:
        receipt = dest / "import-requested"
        if receipt.exists():
            return None
        if (dest / "Reel.fcpbundle").exists():
            raise ValueError("A library already exists for this version. Reconcile its export.")
        with receipt.open("x") as claim:
            claim.write(version)
            claim.flush()
            os.fsync(claim.fileno())
        try:
            return subprocess.Popen(
                ["/usr/bin/open", "-b", "com.apple.FinalCut", str(dest / "timeline.fcpxml")],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=media.environment(),
                pass_fds=(lease,),
            )
        except OSError:
            (dest / "launch-failed").touch()
            return None

    def reconcile(self, grant: str, version: str) -> dict[str, Any]:
        self.active(grant)
        export = Path(
            media.run(
                [
                    "/usr/bin/osascript",
                    "-e",
                    'POSIX path of (choose file with prompt "Choose the exported project XML")',
                ]
            )
            .decode()
            .strip()
        )
        return self.confirm_export(grant, version, export)

    def confirm_export(self, grant: str, version: str, export: Path) -> dict[str, Any]:
        shots = self.plan(grant, version)
        if export.suffix == ".fcpxmld":
            export = export / "Info.fcpxml"
        if export.suffix != ".fcpxml":
            raise ValueError("Choose a Final Cut XML export of this project.")
        with self.directory(grant) as (_, folder):
            try:
                compare_export(
                    export,
                    shots,
                    self.clips(grant),
                    folder,
                    version,
                    self.state / grant / version / "Reel.fcpbundle",
                )
            except (ET.ParseError, KeyError, ZeroDivisionError) as exc:
                raise ValueError("Choose valid project XML re-exported by Final Cut.") from exc
        with self.grant_lock(grant):
            (self.state / grant / version / "confirmed").touch()
        return {
            "version": version,
            "import": "confirmed",
            "sources_online": True,
            "cut_points_match": True,
        }
