"""Build one private preview under the grant named by the editing job."""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any, Protocol

from final_cut import media
from final_cut.editor import Editor, FolderTooLargeError, InventoryTimeoutError
from final_cut.plan import Shot
from final_cut.protocol import Cut, Excerpt, HighlightReel, Recommend


class ReelStage(Protocol):
    def __call__(self, text: str, done: int | None = None, total: int | None = None) -> None: ...


def make_preview(
    editor: Editor,
    grant: str,
    request: HighlightReel,
    execute: Callable[[Excerpt | Recommend | Cut], dict[str, Any]],
    stage: ReelStage,
    stopping: threading.Event,
) -> dict[str, Any] | None:
    """The queue owns the media lock. Every stage uses the ordinary grant and media checks."""
    stage("Scanning footage")
    while not stopping.is_set():
        try:
            inventory = editor.inventory(grant)
            break
        except InventoryTimeoutError as exc:
            if not exc.advanced:
                return {"stage": "Inventory stalled. Check the source drive."}
        except FolderTooLargeError:
            return {"stage": "Select a smaller footage folder."}
    else:
        return None
    while not stopping.is_set():
        editor.active(grant)
        coverage = editor.coverage.inspect(inventory)
        if coverage["status"] == "complete":
            break
        if coverage["status"] not in {"scanning", "resuming_after_budget", "motion_audio_scanning"}:
            return {"stage": coverage["next_step"], "coverage": coverage}
        # Reuse the inventory while its asynchronous scan runs. Ranking and rendering
        # rediscover the originals and fence the final publication against replacement.
        scan = editor.coverage.thread
        while scan and scan.is_alive():
            if stopping.wait(0.5):
                return None
            editor.active(grant)
        if not scan and stopping.wait(0.5):
            return None
    else:
        return None

    candidates = coverage.get("motion_audio", {}).get("candidates", [])
    evidence: list[str] = []
    reviewed: set[tuple[str, int, int]] = set()
    while not stopping.is_set():
        added = False
        total = min(64, len(evidence) + len(candidates))
        for candidate in candidates:
            if stopping.is_set():
                return None
            shot = Shot(clip=candidate["clip"], first=candidate["first"], end=candidate["end"])
            key = (shot.clip, shot.first, shot.end)
            if key in reviewed or len(evidence) == 64:
                continue
            stage("Reviewing excerpts", len(evidence), total)
            item = execute(Excerpt(operation="excerpt", grant=grant, shot=shot))
            if "evidence_id" not in item:
                return {
                    "stage": "An excerpt could not be reviewed. Check the footage and local model.",
                    "gaps": [shot.model_dump()],
                }
            evidence.append(item["evidence_id"])
            reviewed.add(key)
            stage("Reviewing excerpts", len(evidence), total)
            added = True
        if not added:
            return {"stage": "Too little usable footage. Choose a shorter reel or more footage."}
        if stopping.is_set():
            return None
        stage("Choosing highlights")
        ranked = execute(
            Recommend(
                operation="recommend",
                grant=grant,
                evidence=evidence,
                seconds=request.seconds,
                brief=request.brief,
            )
        )
        if "additional_frames_needed" not in ranked:
            return {
                "stage": "Footage changed during review. Check the selected sources.",
                "details": ranked,
            }
        if ranked["additional_frames_needed"]:
            candidates = ranked["additional_candidates"]
            continue
        if stopping.is_set():
            return None
        stage("Rendering preview")
        cut = Cut(operation="cut", grant=grant, shots=ranked["shots"])
        with media.reply_budget(media.PREVIEW_TIMEOUT, seconds=3600):
            result = execute(cut)
        if "preview" not in result:
            return {
                "stage": "Coverage changed before rendering. Check the selected sources.",
                "details": result,
            }
        return {**result, "shot_reasons": ranked["shot_reasons"]}
    return None
