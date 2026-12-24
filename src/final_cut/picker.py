"""Owner-operated macOS folder panel. The socket never waits for a human response."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from final_cut.editor import Editor
from final_cut.media import environment

# Static JXA uses AppKit directly. Paths and consent come only from the local panel.
_PANEL = """
ObjC.import('AppKit')
const app = $.NSApplication.sharedApplication
app.setActivationPolicy($.NSApplicationActivationPolicyAccessory)
const panel = $.NSOpenPanel.openPanel
panel.title = "Veetbot footage folder"
panel.message = "Choose a folder for Veetbot to read. Footage stays on this Mac. " +
    "__AFTER_SELECTION__"
panel.prompt = "Use this folder"
panel.canChooseFiles = false
panel.canChooseDirectories = true
panel.canCreateDirectories = false
panel.allowsMultipleSelection = false
const notes = $.NSButton.checkboxWithTitleTargetAction(
    "Share transcripts and descriptions with the chat model", null, null)
notes.state = 0
notes.sizeToFit
panel.accessoryView = notes
panel.accessoryViewDisclosed = true
app.activateIgnoringOtherApps(true)
// AppKit can return the checkbox state as a string through the JavaScript bridge.
panel.runModal === $.NSModalResponseOK
    ? JSON.stringify({
        folder: ObjC.unwrap(panel.URL.path),
        share_notes: String(notes.state) === "1"
    })
    : "cancelled"
"""

REEL_PICKER_TIMEOUT = 15 * 60

_PENDING = {
    "status": "awaiting_folder",
    "next_step": "Tell the owner this edit is waiting for their reply. Ask them to choose "
    "a folder on the Mac, click Use this folder, then return to this chat and send Done "
    "to start inspection. Call inventory after their reply.",
}


class FolderPicker:
    def __init__(self, editor: Editor) -> None:
        self.lock = threading.Lock()
        self.editor = editor
        self.process: subprocess.Popen[bytes] | None = None
        self.closing: subprocess.Popen[bytes] | None = None
        self.ticket: str | None = None
        self.error: str | None = None
        self.reel_deadline: float | None = None
        self.reel_outcomes: dict[str, dict[str, Any]] = {}
        self.stopping = threading.Event()
        self.manual_reply = False
        self.fail_choice: Callable[[str, str], None] | None = None
        self.unclaimed_choice: Callable[[str], bool] | None = None
        self.release_reason: str | None = None

    @contextlib.contextmanager
    def hold_manual_reply(self) -> Iterator[None]:
        # Entered under the picker lock, released after the socket write or a failed handoff.
        self.manual_reply = True
        try:
            yield
        finally:
            with self.lock:
                self.manual_reply = False

    def _discard_superseded(self) -> None:
        if self.ticket is None:
            return
        with self.editor.grant_lock():
            if self.editor.pending_selection()[0] == self.ticket:
                return
        self.close()
        self.reel_deadline = None
        self.release_reason = None
        self.ticket = None
        self.error = None

    def cancel_reel(self, ticket: str, *, receipt: bool = True, reason: str | None = None) -> None:
        if not receipt and self.ticket == ticket:
            # Admission failed. No queued job will collect an outcome for this panel.
            self.reel_deadline = None
        self.release_reason = (
            reason or self.release_reason or "Folder selection ended. Start a new reel."
        )
        try:
            # Invalidate late choices and restore the prior grant before queue storage can block.
            self.editor.end_selection(ticket, receipt=receipt)
            if receipt and self.fail_choice is not None:
                self.fail_choice(ticket, self.release_reason)
        except (OSError, sqlite3.Error):
            # The watcher retries while live. Restart also reconciles receipt-only tickets.
            return
        finally:
            if self.ticket == ticket:
                self.close()
        self.release_reason = None
        if self.ticket == ticket:
            self.reel_deadline = None
            self.ticket = None
            self.error = None

    def start_reel(self, ticket: str | None = None) -> str:
        self.start(reel=True, ticket=ticket)
        assert self.ticket is not None
        opened = self.ticket
        try:
            threading.Thread(
                target=self._watch_reel, args=(opened,), daemon=True, name="reel-folder-picker"
            ).start()
        except RuntimeError:
            self.cancel_reel(opened, receipt=False)
            raise
        return opened

    def _watch_reel(self, ticket: str) -> None:
        delay = 0.1
        while not self.stopping.wait(delay):
            with self.lock:
                if self.ticket != ticket or self.reel_deadline is None:
                    return
                if self.process is None:
                    # A storage error kept the durable ticket. Retry even if the FIFO is busy.
                    self.cancel_reel(ticket)
                    delay = min(5.0, 2 * delay)
                else:
                    self._advance_reel(ticket)

    def _advance_reel(self, ticket: str) -> dict[str, Any] | None:
        if ticket in self.reel_outcomes:
            return self.reel_outcomes[ticket]
        if self.ticket != ticket or self.reel_deadline is None:
            return None
        try:
            if time.monotonic() >= self.reel_deadline:
                raise TimeoutError
            result = self.result(reel_ticket=ticket)
            if result is None or result.get("status") == "awaiting_folder":
                return result
        except TimeoutError:
            result = {"stage": "Picker expired. Start a new reel to choose a folder."}
            self.cancel_reel(ticket, reason=result["stage"])
        except (OSError, ValueError):
            result = {"stage": "Folder selection ended. Choose a folder to start a new reel."}
            self.cancel_reel(ticket, reason=result["stage"])
        self.reel_outcomes[ticket] = result
        # A single worker admits at most 16 unfinished jobs. Bound unclaimed terminal outcomes.
        if len(self.reel_outcomes) > 256:
            del self.reel_outcomes[next(iter(self.reel_outcomes))]
        return result

    def reel_status(self, ticket: str) -> dict[str, Any] | None:
        result = self._advance_reel(ticket)
        self.reel_outcomes.pop(ticket, None)
        return result

    def start(self, *, reel: bool = False, ticket: str | None = None) -> dict[str, Any]:
        self._discard_superseded()
        if self.manual_reply:
            message = "The Mac is sending the previous folder choice. Retry after its reply."
            if reel:
                raise ValueError(message)
            return {"status": "editor_busy", "next_step": message}
        active = self.editor.recorded_grant()
        if active is not None and (
            self.reel_outcomes.get(active, {}).get("grant") == active
            or (self.unclaimed_choice is not None and self.unclaimed_choice(active))
        ):
            message = "The queue is collecting the previous folder choice. Check reel progress."
            if reel:
                raise ValueError(message)
            return {"status": "editor_busy", "next_step": message}
        if self.closing is not None and self.closing.poll() is None:
            raise ValueError("The previous folder picker is still closing. Retry shortly.")
        self.closing = None
        if self.reel_deadline is not None or (
            self.process is not None and (reel or self.process.poll() is None)
        ):
            if reel:
                raise ValueError(
                    "A folder choice is already open or awaiting collection. Finish it first."
                )
            return _PENDING
        if self.process is not None:
            # A retry can retrieve a completed choice. An explicit new request
            # after dismissal opens a fresh panel in the same turn.
            try:
                result = self.result()
            except (ValueError, OSError):
                pass
            else:
                if result is not None and not reel:
                    return result
        self.ticket = self.editor.begin_selection(ticket, reel=reel)
        self.error = "The Mac could not open the folder picker. Ask to select a folder again."
        instruction = (
            "Click Use this folder to start the background job. Follow progress in chat."
            if reel
            else "After you click Use this folder, return to Veetbot chat and send Done "
            "to start inspection."
        )
        panel = _PANEL.replace("__AFTER_SELECTION__", instruction)
        if self.editor.catalog_host:
            panel = (
                panel.replace("notes.state = 0", "notes.state = 1")
                .replace(
                    "Footage stays on this Mac.",
                    "Technical metadata is saved on your paired server.",
                )
                .replace(
                    "Share transcripts and descriptions with the chat model",
                    "Include transcripts and descriptions in the server catalog and chat",
                )
            )
        try:
            self.process = subprocess.Popen(
                ["/usr/bin/osascript", "-l", "JavaScript", "-e", panel],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=environment(),
            )
        except OSError:
            if reel:
                self.cancel_reel(self.ticket, receipt=False)
            raise
        if reel:
            self.reel_deadline = time.monotonic() + REEL_PICKER_TIMEOUT
        self.error = None
        return _PENDING

    def result(
        self, *, wait: bool = False, reel_ticket: str | None = None
    ) -> dict[str, Any] | None:
        self._discard_superseded()
        if self.reel_deadline is not None and self.ticket != reel_ticket:
            return _PENDING
        if self.error:
            raise ValueError(self.error)
        process = self.process
        if process is None:
            return None
        if not wait and process.poll() is None:
            return _PENDING
        try:
            output, _ = process.communicate(timeout=None if wait else 1)
        except subprocess.TimeoutExpired:
            raise ValueError("The Mac could not read the completed folder selection.") from None
        self.process = None
        self.error = "The Mac could not complete folder selection. Ask to select a folder again."
        if process.returncode:
            raise ValueError(self.error)
        if output.rstrip(b"\r\n") == b"cancelled":
            if self.reel_deadline is None and self.ticket is not None:
                self.editor.end_selection(self.ticket, receipt=False)
                self.ticket = None
            self.error = "Folder selection was cancelled. Ask to select a folder again."
            raise ValueError(self.error)
        try:
            choice = json.loads(output)
        except ValueError:
            raise ValueError(self.error) from None
        if not isinstance(choice, dict):
            raise ValueError(self.error)
        folder, notes = choice.get("folder"), choice.get("share_notes")
        if not isinstance(folder, str) or not Path(folder).is_absolute() or type(notes) is not bool:
            raise ValueError(self.error)
        if self.reel_deadline is not None and time.monotonic() >= self.reel_deadline:
            raise TimeoutError
        try:
            grant = self.editor.select(
                Path(folder), notes, ticket=self.ticket, deadline=self.reel_deadline
            )
        except ValueError as exc:
            self._discard_superseded()
            if self.ticket is None:
                return None
            self.error = str(exc)
            raise
        self.reel_deadline = None
        self.error = None
        return grant

    def close(self) -> None:
        process = self.process
        if process is None:
            return
        self.process = None
        try:
            process.terminate()
            try:
                process.communicate(timeout=1)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate(timeout=1)
        except (OSError, subprocess.TimeoutExpired):
            # Retain one handle for reaping without holding the FIFO or allowing a second panel.
            self.closing = process
