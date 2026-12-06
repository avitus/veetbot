"""Bounded RPC to the editing Mac, including read-only version negotiation."""

from __future__ import annotations

import json
import socket
import time
from pathlib import Path
from typing import Any

from final_cut.protocol import (
    EDITING_PROTOCOL,
    Capabilities,
    HighlightReel,
    Inventory,
    JobStatus,
    ListAnalyzers,
    Request,
)

LEGACY_REFUSAL = "The Mac declined or could not complete this operation."
UPDATE_WORKER = (
    "The connected Mac worker does not support this editing protocol. Update and restart "
    "the Mac editing worker from the hosted connector release, then retry with the existing "
    "folder grant. No editing job was submitted."
)


class EditorConnectionError(Exception):
    def __init__(self, message: str, *, status: str, uncertain: bool = False) -> None:
        super().__init__(message)
        self.uncertain = uncertain
        self.status = status


def _set_remaining_timeout(sock: socket.socket, deadline: float) -> None:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Editing RPC deadline expired.")
    sock.settimeout(remaining)


def exchange(endpoint: Path, request: Request, deadline: float) -> dict[str, Any]:
    can_retry = isinstance(request, (Capabilities, Inventory, JobStatus, ListAnalyzers))
    # Inventory can consume an already-authorized picker ticket. Repeating the read
    # is safe, but losing its first reply can leave the active grant unconfirmed.
    uncertain_after_send = not isinstance(request, (Capabilities, JobStatus, ListAnalyzers))
    limit = 1024 * 1024 if isinstance(request, Inventory) else 131072
    sent = False
    for attempt in range(2):
        try:
            with socket.socket(socket.AF_UNIX) as sock:
                _set_remaining_timeout(sock, deadline)
                sock.connect(str(endpoint))
                _set_remaining_timeout(sock, deadline)
                sent = True
                exclude = (
                    {"catalog_only"}
                    if isinstance(request, HighlightReel) and not request.catalog_only
                    else set()
                )
                sock.sendall(request.model_dump_json(exclude=exclude).encode() + b"\n")
                line = bytearray()
                while len(line) <= limit:
                    _set_remaining_timeout(sock, deadline)
                    chunk = sock.recv(min(65536, limit + 1 - len(line)))
                    if not chunk:
                        raise EOFError
                    end = chunk.find(b"\n")
                    if end >= 0:
                        line.extend(chunk[: end + 1])
                        break
                    line.extend(chunk)
                if len(line) > limit:
                    raise EditorConnectionError(
                        "The Mac reply exceeded the connector size limit.",
                        status="reply_too_large",
                        uncertain=uncertain_after_send,
                    )
                result = json.loads(line)
                if not isinstance(result, dict):
                    raise ValueError
                return result
        except (OSError, EOFError, ValueError) as exc:
            if can_retry and attempt == 0 and time.monotonic() + 0.25 < deadline:
                time.sleep(0.25)
                continue
            if not sent:
                raise EditorConnectionError(
                    "The connector could not reach the editing socket. Check the Mac worker "
                    "and its private connection.",
                    status="socket_unreachable",
                ) from exc
            message = (
                "The Mac did not return a complete read reply. Check its private connection "
                "and retry the read with the existing folder."
                if can_retry
                else "Mac acknowledgement lost. Check the job or version before retrying."
            )
            raise EditorConnectionError(
                message, status="reply_incomplete", uncertain=uncertain_after_send
            ) from exc
    raise AssertionError("Unreachable editing RPC retry state.")


def queue_problem(
    endpoint: Path,
    grant: str | None,
    deadline: float,
    *,
    require_reel: bool = False,
    require_analyzers: bool = False,
) -> dict[str, str] | None:
    """Check support without opening a picker, enqueuing work or inspecting footage."""
    deadline = min(deadline, time.monotonic() + 5)
    response = exchange(endpoint, Capabilities(operation="capabilities"), deadline)
    version = response.get("editing_protocol")
    if type(version) is int and version == EDITING_PROTOCOL:
        if (require_analyzers or require_reel) and response.get("subject_sharpness") is not True:
            return {"status": "worker_update_required", "next_step": UPDATE_WORKER}
        if require_reel and (
            response.get("highlight_reel") is not True
            or response.get("stability_screening") is not True
        ):
            return {"status": "worker_update_required", "next_step": UPDATE_WORKER}
        return None
    if grant and not require_reel and response == {"error": LEGACY_REFUSAL}:
        # The first queue release predates capabilities. Its status lookup has a
        # distinct unknown-job response. Zero cannot be a UUID4 job generated by the Mac.
        status = exchange(
            endpoint, JobStatus(operation="job_status", grant=grant, job="0" * 32), deadline
        )
        if status == {"error": "Unknown editing job for this folder."}:
            return None
        if status != {"error": LEGACY_REFUSAL}:
            return {
                "status": "editing_readiness_unconfirmed",
                "next_step": str(
                    status.get("error") or "Check the Mac worker and selected folder."
                ),
            }
    if "editing_protocol" in response or response == {"error": LEGACY_REFUSAL}:
        return {"status": "worker_update_required", "next_step": UPDATE_WORKER}
    return {
        "status": "editing_readiness_unconfirmed",
        "next_step": "Check the Mac worker and connection. Editing readiness is unconfirmed.",
    }
