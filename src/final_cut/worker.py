"""Local owner process. The assistant has no operation that accepts a path or command."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import re
import socket
import socketserver
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from _thread import LockType
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from final_cut import media
from final_cut.catalog import CatalogStoppedError, FootageCatalog
from final_cut.coverage import inventory_ids
from final_cut.editor import (
    MAX_FOLDER_CLIPS,
    Editor,
    FolderSelectionPendingError,
    FolderTooLargeError,
    InventoryTimeoutError,
    ReelSelectionPendingError,
    preview_verified,
)
from final_cut.jobs import EditJobs
from final_cut.picker import FolderPicker
from final_cut.plan import Shot, revised
from final_cut.protocol import (
    EDITING_PROTOCOL,
    REQUEST,
    AnalyzeRange,
    Capabilities,
    Cut,
    Excerpt,
    Handoff,
    HighlightReel,
    Inventory,
    JobStatus,
    ListAnalyzers,
    Recommend,
    Request,
    RetryPublication,
    ReviewExcerpts,
    Revision,
    Select,
)
from final_cut.reel import ReelStage, make_preview


def dispatch(
    editor: Editor,
    request: Request,
    picker: FolderPicker,
    *,
    media_lock: LockType | None = None,
    acknowledgement: contextlib.ExitStack | None = None,
) -> dict[str, Any]:
    if isinstance(request, ListAnalyzers):
        from final_cut.video_tasks import installed

        return {"tasks": installed()}
    if isinstance(request, Capabilities):
        return {
            "editing_protocol": EDITING_PROTOCOL,
            "highlight_reel": True,
            "footage_catalog": bool(editor.catalog_host),
            "stability_screening": True,
            "subject_sharpness": True,
        }
    if isinstance(request, (HighlightReel, RetryPublication)):
        raise ValueError("Use the editing queue for this operation.")
    if isinstance(request, (Select, Inventory)):
        with picker.lock:
            selection = picker.start() if isinstance(request, Select) else picker.result()
            if selection and "grant" in selection and acknowledgement is not None:
                acknowledgement.enter_context(picker.hold_manual_reply())
        if isinstance(request, Select):
            assert selection is not None
            return selection
        if selection and selection.get("status") == "awaiting_folder":
            return selection
    if isinstance(request, Handoff) and request.operation == "deliver":
        return editor.deliver(request.grant, request.version, media_lock=media_lock)
    with media.foreground_slot(media_lock) as acquired:
        if not acquired:
            return media.editor_busy()
        return _dispatch_media(editor, request)


def excerpt_failure(exc: Exception) -> tuple[bool, str]:
    """Describe the failed tool without exposing paths, command arguments or stderr."""
    cause = exc.__cause__ or exc
    timed_out = str(exc) == media.EXCERPT_TIMEOUT or isinstance(cause, subprocess.TimeoutExpired)
    step = "Excerpt review"
    if isinstance(cause, (subprocess.CalledProcessError, subprocess.TimeoutExpired)):
        args = cause.cmd
        if isinstance(args, list):
            if args[:3] == ["nice", "-n", "10"]:
                args = args[3:]
            if args:
                step = {
                    "ffmpeg": "Media decoding or rendering",
                    "ffprobe": "Media inspection",
                    "whisper": "Speech analysis",
                    "mlx_vlm.generate": "Audiovisual model",
                }.get(Path(args[0]).name, step)
    return timed_out, f"{step} timed out." if timed_out else f"{step} failed."


def _dispatch_media(
    editor: Editor,
    request: Inventory
    | AnalyzeRange
    | Recommend
    | Cut
    | Revision
    | Excerpt
    | Handoff
    | ReviewExcerpts
    | JobStatus,
    *,
    screened: tuple[Shot, ...] | None = None,
) -> dict[str, Any]:
    if isinstance(request, AnalyzeRange):
        from final_cut.video_tasks import run_range

        with media.reply_budget("Video analysis timed out."):
            return run_range(editor, request.grant, request.task, request.shot)
    if isinstance(request, Inventory):
        try:
            inventory = editor.inventory()
        except InventoryTimeoutError as exc:
            return {
                "status": "inventory_in_progress" if exc.advanced else "inventory_stalled",
                "inspected_clips": exc.inspected,
                "next_step": (
                    "Call inventory again to continue checking the remaining sources."
                    if exc.advanced
                    else "A source could not be checked in time. Check the source drive, "
                    "then ask to retry inventory."
                ),
            }
        except FolderTooLargeError as exc:
            return {
                "status": "folder_too_large",
                "clip_limit": MAX_FOLDER_CLIPS,
                "next_step": f"The selected folder exceeds the reader limit. {exc} "
                "Explain the limit in chat and wait for the owner to choose another folder.",
            }
        return {
            "editing_protocol": EDITING_PROTOCOL,
            "footage_catalog": bool(editor.catalog_host),
            "coverage": editor.coverage.inspect(inventory),
            **inventory,
        }
    if isinstance(request, (Recommend, Cut, Revision)):
        reason = (
            media.PREVIEW_TIMEOUT
            if isinstance(request, (Cut, Revision))
            else "Highlight ranking timed out."
        )
        with media.reply_budget(reason):
            needed = set()
            shots = []
            if isinstance(request, Revision):
                parent = editor.plan(request.grant, request.version)
                shots = revised(parent, request.changes)
                needed = {s.clip for s in shots} - {s.clip for s in parent}
                if not needed:
                    return editor.cut(request.grant, shots, request.version)
            elif isinstance(request, Cut):
                needed = {s.clip for s in request.shots}
            inventory = editor.inventory(request.grant)
            coverage = editor.coverage.inspect(inventory)
            if coverage["status"] != "complete":
                return {"grant": request.grant, "status": "coverage_required", "coverage": coverage}
            current_ids = set(inventory_ids(inventory))
            if not needed.issubset(current_ids):
                raise ValueError("Use clip IDs from the current footage inventory.")
            if isinstance(request, Revision):
                return editor.cut(request.grant, shots, request.version)
            if isinstance(request, Cut):
                if screened is not None:
                    return editor.cut(request.grant, request.shots, stability_checked=True)
                return editor.cut(request.grant, request.shots)
            return editor.recommend(
                request.grant,
                request.evidence,
                request.seconds,
                request.brief,
                current_ids=current_ids,
                screened=screened,
            )
    if isinstance(request, Excerpt):
        # The excerpt operation only writes a grant-scoped local cache. A transient
        # render or analyzer failure can be retried within the same RPC deadline.
        with media.reply_budget(media.EXCERPT_TIMEOUT):
            for attempt in range(1, 4):
                editor.active(request.grant)
                try:
                    result = editor.excerpt(request.grant, request.shot, request.analyze)
                except ReelSelectionPendingError:
                    raise
                except (OSError, ValueError, subprocess.SubprocessError) as exc:
                    editor.active(request.grant)
                    retryable = isinstance(
                        exc, (OSError, subprocess.SubprocessError)
                    ) or isinstance(exc.__cause__, (OSError, subprocess.SubprocessError))
                    if retryable and attempt < 3 and str(exc) != media.EXCERPT_TIMEOUT:
                        continue
                    timed_out, reason = excerpt_failure(exc)
                    return {
                        "status": "excerpt_gap",
                        "timed_out": timed_out,
                        "reason": reason,
                        "clip": request.shot.clip,
                        "first": request.shot.first,
                        "end": request.shot.end,
                        "attempts": attempt,
                        "next_step": "Report this unreviewed range. Check the source, local model "
                        "and free disk space, then retry before ranking this candidate.",
                    }
                return {**result, "attempts": attempt}
            raise AssertionError("Unreachable excerpt retry state.")
    if isinstance(request, (ReviewExcerpts, JobStatus)):
        raise ValueError("Use the editing queue for this operation.")
    assert request.operation == "reconcile"
    return editor.reconcile(request.grant, request.version)


def clear_stale_socket(endpoint: Path) -> None:
    try:
        entry = endpoint.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(entry.st_mode) or entry.st_uid != os.getuid():
        raise ValueError("The editor socket path is occupied. Check the private state directory.")
    with socket.socket(socket.AF_UNIX) as probe:
        probe.settimeout(1)
        try:
            probe.connect(str(endpoint))
        except ConnectionRefusedError:
            endpoint.unlink()
        else:
            raise ValueError("An editing worker is already running.")


@contextlib.contextmanager
def worker_slot(endpoint: Path) -> Iterator[None]:
    with endpoint.with_suffix(".lock").open("a+b") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("An editing worker is already running.") from exc
        clear_stale_socket(endpoint)
        yield


def playback_handler(editor: Editor, jobs: EditJobs | None = None) -> type[BaseHTTPRequestHandler]:
    class Playback(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            pass

        def do_HEAD(self) -> None:
            self.do_GET()

        def do_GET(self) -> None:
            progress = re.fullmatch(r"/([a-f0-9]{32})/([a-f0-9]{32})/progress\.json", self.path)
            if progress and jobs and self.headers.get("Host") == f"127.0.0.1:{editor.port}":
                grant, job = progress.groups()
                try:
                    data = json.dumps(jobs.status(grant, job, public=True)).encode()
                    with editor.receipt_lock(grant):
                        self.connection.settimeout(2)
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Cache-Control", "no-store")
                        self.send_header("X-Content-Type-Options", "nosniff")
                        self.send_header("Content-Length", str(len(data)))
                        self.end_headers()
                        if self.command != "HEAD":
                            self.wfile.write(data)
                except sqlite3.Error:
                    self.send_error(503)
                except (ValueError, OSError):
                    self.send_error(404)
                return
            match = re.fullmatch(
                r"/(?:coverage/([a-f0-9]{10}\.[a-f0-9]{64})/)?([a-f0-9]{32})/([a-f0-9]{32})/"
                r"(preview\.mp4|movie\.mp4|excerpt\.mp4|sheet\.jpg|coverage\.json|motion-audio\.json|[a-f0-9]{32}\.jpg|timeline\.fcpxml)",
                self.path,
            )
            if self.headers.get("Host") != f"127.0.0.1:{editor.port}" or not match:
                self.send_error(404)
                return
            ticket, grant, artifact, name = match.groups()
            protected = name in {"coverage.json", "motion-audio.json"} or bool(
                re.fullmatch(r"[a-f0-9]{32}\.jpg", name)
            )
            if protected != bool(ticket) or (
                ticket and not editor.coverage.valid_ticket(ticket, grant, artifact)
            ):
                self.send_error(404)
                return
            try:
                editor.active(grant)
                path = editor.state / grant / artifact / name
                file = path.open("rb")
            except (ValueError, OSError):
                self.send_error(404)
                return
            with file:
                size = os.fstat(file.fileno()).st_size
                first, end = 0, size
                span = self.headers.get("Range")
                if span:
                    part = re.fullmatch(r"bytes=(\d+)-(\d*)", span)
                    if part:
                        first = int(part[1])
                        end = min(size, int(part[2]) + 1) if part[2] else size
                    if not part or not 0 <= first < end:
                        self.send_error(416)
                        return
                self.send_response(206 if span else 200)
                self.send_header(
                    "Content-Type",
                    {
                        ".mp4": "video/mp4",
                        ".jpg": "image/jpeg",
                        ".json": "application/json",
                        ".fcpxml": "application/xml",
                    }[path.suffix],
                )
                if path.suffix == ".fcpxml":
                    self.send_header(
                        "Content-Disposition", f'attachment; filename="Veetbot-{artifact}.fcpxml"'
                    )
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(end - first))
                if span:
                    self.send_header("Content-Range", f"bytes {first}-{end - 1}/{size}")
                self.end_headers()
                file.seek(first)
                remaining = end - first if self.command != "HEAD" else 0
                self.connection.settimeout(2)
                while remaining:
                    try:
                        with editor.grant_lock(grant):
                            if ticket and not editor.coverage.valid_ticket(ticket, grant, artifact):
                                return
                            chunk = file.read(min(remaining, 65536))
                            if not chunk:
                                return
                            self.wfile.write(chunk)
                    except (ValueError, OSError):
                        return
                    remaining -= len(chunk)

    return Playback


def serve(editor: Editor, endpoint: Path) -> None:
    picker = FolderPicker(editor)

    media_lock = threading.Lock()

    def execute(request: Excerpt | Cut | Revision) -> dict[str, Any]:
        with media_lock:
            return dispatch(editor, request, picker)

    def build_reel(
        request: HighlightReel, job: str, stage: ReelStage, stopping: threading.Event
    ) -> dict[str, Any] | None:
        grant = request.grant
        assert grant is not None
        if picker.ticket == grant:
            stage("Choose a footage folder on this Mac")
        while not stopping.is_set():
            with picker.lock:
                selected = picker.reel_status(grant)
                if (
                    selected is None
                    and editor.recorded_grant() != grant
                    and editor.end_selection(grant)
                ):
                    return {"stage": "Picker interrupted. Start a new reel to choose a folder."}
                if selected and "stage" in selected:
                    return selected
                if not selected or selected.get("status") != "awaiting_folder":
                    editor.active(grant)
                    jobs.claim_choice(job, grant)
                    break
            if stopping.wait(0.25):
                return None
        else:
            return None
        with media_lock:
            try:
                retained = jobs.pending_catalog_edit(job)
                if retained is not None:
                    outcome, publication = retained
                    if not editor.catalog_host or not preview_verified(
                        editor.state / grant / outcome["version"]
                    ):
                        return {
                            "stage": "The saved preview could not be verified. Start a new reel."
                        }
                    catalog = FootageCatalog(editor, grant, editor.catalog_host, stopping, stage)
                    outcome["catalog_edit"] = catalog.publish_edit(publication)
                    return outcome
                return make_preview(
                    editor,
                    grant,
                    request,
                    lambda r, checked: _dispatch_media(editor, r, screened=checked),
                    stage,
                    stopping,
                    job=job,
                    retain_edit=lambda result, edit: jobs.retain_catalog_edit(
                        job, grant, result, edit
                    ),
                )
            except CatalogStoppedError:
                return None

    @contextlib.contextmanager
    def handle_request(request: Request) -> Iterator[dict[str, Any]]:
        if isinstance(request, HighlightReel) and request.grant is None:
            with (
                picker.lock,
                jobs.submission(
                    request,
                    select_folder=lambda: picker.start_reel(request.receipt_id),
                    cancel_folder=lambda ticket: picker.cancel_reel(ticket, receipt=False),
                ) as receipt,
            ):
                yield receipt
        elif isinstance(request, HighlightReel):
            with jobs.submission(request) as receipt:
                yield receipt
        elif isinstance(request, RetryPublication):
            yield jobs.retry_publication(request.grant, request.job)
        elif isinstance(request, JobStatus):
            yield jobs.status(request.grant, request.job)
        elif isinstance(request, ReviewExcerpts) or (
            isinstance(request, (Excerpt, Cut, Revision)) and request.background
        ):
            with jobs.submission(request) as receipt:
                yield receipt
        else:
            with contextlib.ExitStack() as acknowledgement:
                yield dispatch(
                    editor, request, picker, media_lock=media_lock, acknowledgement=acknowledgement
                )

    class RPC(socketserver.StreamRequestHandler):
        def handle(self) -> None:
            self.connection.settimeout(300)
            try:
                line = self.rfile.readline(65537)
                if not line:
                    return
                if len(line) > 65536:
                    raise ValueError("Request is too large.")
                request = REQUEST.validate_json(line)
                with handle_request(request) as result:
                    grant = getattr(request, "grant", None) or result.get("grant")
                    # A repair reply only acknowledges queue admission. It contains no
                    # folder data and remains accurate if the picker opens after commit.
                    if isinstance(request, RetryPublication):
                        self.connection.settimeout(2)
                    elif grant:
                        lock = (
                            editor.receipt_lock
                            if isinstance(request, (HighlightReel, JobStatus))
                            else editor.grant_lock
                        )
                        with lock(grant):
                            self.connection.settimeout(2)
                            self.wfile.write(json.dumps(result).encode() + b"\n")
                        return
            except sqlite3.Error:
                result = {"error": "Editing queue storage is unavailable. Retry shortly."}
            except FileNotFoundError:
                result = {"error": "Missing source or Mac tool. Restore it and inspect again."}
            except (ValueError, OSError, subprocess.SubprocessError) as exc:
                # Input validation and system exceptions can contain paths or arguments.
                message = (
                    str(exc)
                    if type(exc) is ValueError or isinstance(exc, FolderSelectionPendingError)
                    else "The Mac declined or could not complete this operation."
                )
                result = {"error": message}
            self.wfile.write(json.dumps(result).encode() + b"\n")

    with (
        worker_slot(endpoint),
        contextlib.closing(EditJobs(editor, execute, build_reel)) as jobs,
        ThreadingHTTPServer(("127.0.0.1", editor.port), playback_handler(editor, jobs)) as http,
        socketserver.ThreadingUnixStreamServer(str(endpoint), RPC) as rpc,
    ):
        jobs.recover_selection()
        picker.fail_choice = jobs.fail_choice
        picker.unclaimed_choice = jobs.unclaimed_choice
        jobs.thread.start()
        os.chmod(endpoint, 0o600)
        threading.Thread(target=http.serve_forever, daemon=True).start()
        try:
            rpc.serve_forever()
        finally:
            jobs.close()
            rpc.server_close()
            editor.coverage.cancel.set()
            if editor.coverage.thread:
                editor.coverage.thread.join()
            picker.stopping.set()
            with picker.lock:
                picker.close()
            http.shutdown()
            endpoint.unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action", choices=("serve", "select", "revoke", "cleanup-analysis", "retry-publication")
    )
    parser.add_argument(
        "--state", type=Path, default=Path.home() / "Library/Application Support/Veetbot/Edit"
    )
    parser.add_argument("--port", type=int, default=59381)
    parser.add_argument("--model", type=Path)
    parser.add_argument("--catalog-host", help="Paired SSH alias for the footage catalog receiver.")
    parser.add_argument("--grant", help="Folder grant from the editing receipt to repair.")
    parser.add_argument("--job", help="Job from the editing receipt to repair.")
    args = parser.parse_args()
    os.umask(0o077)
    editor = Editor(args.state, args.port, args.model)
    editor.catalog_host = args.catalog_host
    if args.action == "retry-publication":
        from final_cut.connection import EditorConnectionError, exchange

        if not args.grant or not args.job:
            parser.error("A publication retry requires --grant and --job from the receipt.")
        try:
            request = RetryPublication(
                operation="retry_publication", grant=args.grant, job=args.job
            )
            reply = exchange(editor.state / "editor.sock", request, time.monotonic() + 10)
        except (ValueError, EditorConnectionError) as exc:
            parser.exit(1, f"Could not request catalog publication: {exc}\n")
        if "error" in reply:
            parser.exit(1, f"{reply['error']}\n")
        print(f"Catalog publication status: {reply['status']}")
    elif args.action == "revoke":
        editor.revoke()
    elif args.action == "cleanup-analysis":
        from final_cut.stability import cleanup_analysis

        try:
            cleanup_analysis(editor.state)
        except (OSError, ValueError):
            parser.exit(1, "Private analysis cleanup is unconfirmed. Retry before downgrading.\n")
    elif args.action == "select":
        picker = FolderPicker(editor)
        try:
            picker.start()
            picker.result(wait=True)
        finally:
            picker.close()
    else:
        if sys.platform != "darwin":
            parser.error("Run the editor on the Mac with Final Cut installed.")
        serve(editor, editor.state / "editor.sock")


if __name__ == "__main__":
    main()
