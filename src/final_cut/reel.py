"""Build one private preview under the grant named by the editing job."""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any, Protocol

from final_cut import media, stability
from final_cut.editor import (
    Editor,
    FolderTooLargeError,
    InventoryTimeoutError,
    ReelSelectionPendingError,
)
from final_cut.plan import Shot
from final_cut.protocol import Cut, Excerpt, HighlightReel, Recommend


class ReelStage(Protocol):
    def __call__(self, text: str, done: int | None = None, total: int | None = None) -> None: ...


def make_preview(
    editor: Editor,
    grant: str,
    request: HighlightReel,
    execute: Callable[[Excerpt | Recommend | Cut, tuple[Shot, ...] | None], dict[str, Any]],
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
    examined: list[Shot] = []
    eligible: list[Shot] = []
    native = stability.NativeSession()
    methods: dict[str, int] = {}
    excluded = trimmed = 0
    ranked: dict[str, Any] = {}
    while candidates and len(evidence) < 64 and len(examined) < 128 and not stopping.is_set():
        for candidate in candidates:
            if stopping.is_set():
                return None
            if len(evidence) == 64 or len(examined) == 128:
                break
            original = Shot(clip=candidate["clip"], first=candidate["first"], end=candidate["end"])
            if original in examined:
                continue
            examined.append(original)
            stage("Checking camera stability")
            try:
                ranges, method = stability.screen(editor, grant, original, native)
            except ReelSelectionPendingError:
                raise
            except (ValueError, OSError):
                editor.active(grant)
                ranges, method = [], "analysis_unavailable"
            methods[method] = methods.get(method, 0) + 1
            if not ranges:
                excluded += 1
            elif ranges != [original]:
                trimmed += 1
            for shot in ranges:
                if stopping.is_set():
                    return None
                if len(evidence) == 64:
                    break
                stage("Reviewing excerpts", len(evidence), len(evidence) + 1)
                item = execute(Excerpt(operation="excerpt", grant=grant, shot=shot), None)
                if "evidence_id" not in item:
                    return {
                        "stage": "An excerpt could not be reviewed. Check the footage and model.",
                        "gaps": [shot.model_dump()],
                    }
                evidence.append(item["evidence_id"])
                eligible.append(shot)
                stage("Reviewing excerpts", len(evidence), len(evidence))
        if stopping.is_set():
            return None
        if evidence:
            stage("Choosing highlights")
            ranked = execute(
                Recommend(
                    operation="recommend",
                    grant=grant,
                    evidence=evidence,
                    seconds=request.seconds,
                    brief=request.brief,
                ),
                tuple(examined),
            )
            if "additional_frames_needed" not in ranked:
                return {"stage": "Footage changed during review. Check the selected sources."}
            if not ranked["additional_frames_needed"]:
                break
            candidates = ranked["additional_candidates"]
        elif editor.coverage.sweep:
            from final_cut.motion import shortlist

            _, pool, _ = editor.coverage.sweep.snapshot()
            candidates = shortlist(pool, reviewed=tuple(examined))
        else:
            candidates = []
        candidates = [
            c
            for c in candidates
            if not any(
                (c["clip"], c["first"], c["end"]) == (s.clip, s.first, s.end) for s in examined
            )
        ]
    if stopping.is_set():
        return None
    report = {
        "stability_methods": methods,
        "screened_ranges": len(examined),
        "excluded_ranges": excluded,
        "trimmed_ranges": trimmed,
    }
    if examined and methods.get("analysis_unavailable") == len(examined):
        return {
            "stage": "Camera stability could not be measured on the selected footage.",
            **report,
        }
    if not eligible:
        return {"stage": "The screened footage contains no usable stable range.", **report}
    if not ranked.get("shots") or (
        ranked["additional_frames_needed"] and not (excluded or trimmed)
    ):
        return {
            "stage": "Too little usable footage. Choose a shorter reel or more footage.",
            **report,
        }
    cut = Cut(operation="cut", grant=grant, shots=ranked["shots"])
    if not all(stability.contains(eligible, shot) for shot in cut.shots):
        raise ValueError("The automatic cut exceeds its stability-checked footage.")
    stage("Rendering preview")
    with media.reply_budget(media.PREVIEW_TIMEOUT, seconds=3600):
        result = execute(cut, tuple(examined))
    if "preview" not in result:
        return {"stage": "Coverage changed before rendering. Check the selected sources."}
    return {
        **result,
        "shot_reasons": ranked["shot_reasons"],
        **report,
        "additional_frames_needed": ranked["additional_frames_needed"],
    }
