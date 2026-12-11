"""Build one private preview under the grant named by the editing job."""

from __future__ import annotations

import json
import math
import threading
from collections.abc import Callable
from fractions import Fraction
from typing import Any, Protocol

from final_cut import media, stability, video_tasks
from final_cut.catalog import CatalogEdit, FootageCatalog, key
from final_cut.editor import (
    Editor,
    FolderTooLargeError,
    InventoryTimeoutError,
    ReelSelectionPendingError,
    write_json,
)
from final_cut.plan import Shot
from final_cut.progress import checkpoint as work_checkpoint
from final_cut.progress import completed, quantity, shot_counts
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
    *,
    job: str | None = None,
    retain_edit: Callable[[dict[str, Any], CatalogEdit], None] | None = None,
) -> dict[str, Any] | None:
    """The queue owns the media lock. Every stage uses the ordinary grant and media checks."""
    catalog = None
    if editor.catalog_host:
        catalog = FootageCatalog(editor, grant, editor.catalog_host, stopping, stage)
    elif request.catalog_only:
        return {"stage": "Configure the Mac worker's footage catalog server."}
    stage("Scanning footage · 0 clips found")
    while not stopping.is_set():
        try:
            inventory = editor.inventory(grant, progress=stage)
            break
        except InventoryTimeoutError as exc:
            if not exc.advanced:
                return {"stage": "Inventory stalled. Check the source drive."}
        except FolderTooLargeError:
            return {"stage": "Select a smaller footage folder."}
    else:
        return None
    clip_count = len(inventory["clips"])
    completed("Scanned folder", quantity(clip_count, "clip"))
    if catalog:
        catalog.identify(inventory)
        completed("Identified originals", quantity(len(catalog.sources), "clip"))
    stage(f"Preparing folder analysis · {quantity(clip_count, 'clip')}")
    while not stopping.is_set():
        editor.active(grant)
        coverage = (
            editor.coverage.inspect(inventory, restore=catalog.restore_motion)
            if catalog
            else editor.coverage.inspect(inventory)
        )
        if coverage["status"] == "complete":
            motion = coverage.get("motion_audio", {})
            if "analyzed_ranges" in motion:
                ranges = motion["analyzed_ranges"]
                detail = (
                    f"{quantity(ranges, 'range')} from {quantity(motion['analyzed_clips'], 'clip')}"
                )
                if catalog:
                    restored = catalog.restored_motion_count
                    detail += f" · {restored} restored · {ranges - restored} newly measured"
                completed("Checked motion and audio", detail)
            break
        if coverage["status"] not in {"scanning", "resuming_after_budget", "motion_audio_scanning"}:
            return {"stage": coverage["next_step"], "coverage": coverage}
        # Reuse the inventory while its asynchronous scan runs. Ranking and rendering
        # rediscover the originals and fence the final publication against replacement.
        scan = editor.coverage.thread
        while scan and scan.is_alive():
            label = editor.coverage.scan_stage(grant, coverage)
            if label:
                stage(label)
            if stopping.wait(0.5):
                return None
            editor.active(grant)
        if not scan and stopping.wait(0.5):
            return None
    else:
        return None

    def render(cut: Cut, summary: dict[str, Any]) -> dict[str, Any]:
        completed("Selected highlights", shot_counts(cut.shots))
        stage(f"Rendering preview · {shot_counts(cut.shots)}")
        with media.reply_budget(media.PREVIEW_TIMEOUT, seconds=3600):
            result = execute(cut, tuple(cut.shots))
        if "preview" not in result:
            return {"stage": "Coverage changed before rendering. Check the selected sources."}
        completed("Verified preview", shot_counts(cut.shots))
        summary = {
            **summary,
            "selected_clips": len({s.clip for s in cut.shots}),
            "selected_shots": len(cut.shots),
        }
        if catalog and job:
            stage(f"Saving the verified edit · {shot_counts(cut.shots)}")
            edit = catalog.prepare_edit(job, request, cut, result, summary)
            if retain_edit:
                retain_edit({**result, **summary}, edit)
            result["catalog_edit"] = catalog.publish_edit(edit)
        return {**result, **summary}

    checkpoint = None
    scope = {}
    if catalog and job and not request.catalog_only and editor.coverage.sweep:
        scope = {
            "job": job,
            "snapshot": editor.coverage.sweep.directory.name,
            "tasks": catalog.revisions,
            "request": request.model_dump(),
            "catalog_host": editor.catalog_host,
        }
        checkpoint = editor.state / grant / "current-reel-plan.json"
        try:
            saved = json.loads(checkpoint.read_bytes())
            saved_cut = Cut.model_validate(saved["cut"])
            saved_summary = saved["summary"]
        except (FileNotFoundError, ValueError, KeyError, TypeError):
            pass
        else:
            if (
                saved.get("scope") == scope
                and saved.get("checksum") == key(scope, saved["cut"], saved_summary)
                and saved_cut.grant == grant
                and isinstance(saved_summary, dict)
            ):
                return render(saved_cut, saved_summary)

    catalog_result = {}
    if catalog:
        if editor.coverage.sweep is None:
            return {"stage": "The selected folder contains no catalogable footage."}
        catalog_result = {"catalog": catalog.build(editor.coverage.sweep)}
        completed("Cataloged footage", quantity(catalog_result["catalog"]["clips"], "clip"))
        if request.catalog_only:
            return catalog_result

    candidates = coverage.get("motion_audio", {}).get("candidates", [])
    if catalog and catalog.scenes:
        stage(f"Comparing scenes · {quantity(len(catalog.scenes), 'scene')}")
        candidates = [*candidates, *catalog.editorial_candidates(request.seconds, request.brief)]
    evidence: list[str] = []
    examined: list[Shot] = []
    eligible: list[Shot] = []
    attempted: set[tuple[str, int, int]] = set()
    gaps: list[dict[str, Any]] = []
    retries = 0
    native = stability.NativeSession()
    methods: dict[str, int] = {}
    focus_methods: dict[str, int] = {}
    excluded = trimmed = 0
    soft_frames = uncertain_frames = shake_frames = focus_gaps = short_frames = 0
    uncertain: list[Shot] = []
    ranked: dict[str, Any] = {}
    while (candidates or uncertain) and len(evidence) < 64 and not stopping.is_set():
        ready: list[Shot] = []
        if not candidates or len(examined) == 128:
            ready, uncertain = uncertain, []
            candidates = []
        for candidate in candidates:
            if stopping.is_set():
                return None
            # Ranking requires coverage of the initial nominations. On later
            # batches, already queued sharp excerpts reserve the remaining slots.
            if (ranked and len(evidence) + len(ready) >= 64) or len(examined) == 128:
                break
            original = Shot(clip=candidate["clip"], first=candidate["first"], end=candidate["end"])
            if original in examined:
                continue
            examined.append(original)
            stage(f"Checking camera stability · {shot_counts(examined, 'range')} considered")
            try:
                if catalog:
                    spans, method = catalog.spans(original, "stability")
                    assert editor.coverage.sweep is not None
                    fps = Fraction(editor.coverage.sweep.clips[original.clip].fps)
                    minimum = min(original.end - original.first, math.ceil(fps))
                    ranges = [
                        Shot(clip=original.clip, first=s.first, end=s.end)
                        for s in spans
                        if s.state == "usable" and s.end - s.first >= minimum
                    ]
                else:
                    ranges, method = stability.screen(editor, grant, original, native)
            except ReelSelectionPendingError:
                raise
            except (ValueError, OSError):
                editor.active(grant)
                ranges, method = [], "analysis_unavailable"
            methods[method] = methods.get(method, 0) + 1
            if method != "analysis_unavailable":
                shake_frames += original.end - original.first - sum(s.end - s.first for s in ranges)
            usable_count = 0
            if ranges:
                stage(f"Checking subject sharpness · {shot_counts(examined, 'range')} considered")
                try:
                    focus, focus_method = (
                        catalog.spans(original, "focus")
                        if catalog
                        else video_tasks.focus_ranges(editor, grant, original)
                    )
                    focus_methods[focus_method] = focus_methods.get(focus_method, 0) + 1
                except ReelSelectionPendingError:
                    raise
                except (ValueError, OSError):
                    editor.active(grant)
                    focus = []
                    focus_gaps += 1
                # Both inventory formats describe one common editing frame rate.
                fps = Fraction(inventory.get("fps") or inventory["clips"][0]["fps"])
                for stable in ranges:
                    minimum = min(stable.end - stable.first, math.ceil(fps))
                    for span in focus:
                        first, end = max(stable.first, span.first), min(stable.end, span.end)
                        if end <= first:
                            continue
                        if span.state == "excluded":
                            soft_frames += end - first
                            continue
                        if end - first < minimum:
                            short_frames += end - first
                            continue
                        piece = Shot(clip=stable.clip, first=first, end=end)
                        if span.state == "uncertain":
                            uncertain.append(piece)
                            uncertain_frames += end - first
                        else:
                            ready.append(piece)
                        usable_count += end - first
            if not usable_count:
                excluded += 1
            elif usable_count < original.end - original.first:
                trimmed += 1
        if examined:
            completed("Screened candidates", f"{shot_counts(examined, 'range')} considered")
        # Different nominations can screen down to the same excerpt.
        batch = []
        for piece in ready:
            identity = (piece.clip, piece.first, piece.end)
            if identity not in attempted:
                attempted.add(identity)
                batch.append(piece)
        for index, shot in enumerate(batch):
            if stopping.is_set():
                return None
            if len(evidence) == 64:
                break
            processed = len(evidence) + len(gaps)
            batch_target = processed + min(64 - len(evidence), len(batch) - index)
            position = f"excerpt {processed + 1} of {batch_target}"
            stage(
                f"Reviewing excerpts · {position}, "
                f"{quantity(len({s.clip for s in eligible} | {shot.clip}), 'clip')} in review",
                processed,
                batch_target,
            )
            cached = editor.excerpt_directory(grant, shot, analyze=True).exists()
            review = Excerpt(operation="excerpt", grant=grant, shot=shot)
            item = execute(review, None)
            if item.get("status") == "excerpt_gap" and item.get("timed_out"):
                if stopping.is_set():
                    return None
                editor.active(grant)
                stage(f"Retrying {position} · {item['reason']}", processed, batch_target)
                retries += 1
                item = execute(review, None)
                completed("Retried excerpt reviews", quantity(retries, "excerpt"))
            if item.get("status") == "excerpt_gap":
                reason = item["reason"]
                gaps.append({**shot.model_dump(), "reason": reason})
                completed(
                    "Skipped unreviewed excerpts", f"{quantity(len(gaps), 'excerpt')} · {reason}"
                )
                stage(f"Skipped {position} · {reason}", processed + 1, batch_target)
                continue
            if "evidence_id" not in item:
                return {
                    "stage": "Excerpt review was interrupted. Check the selected sources.",
                    "gaps": gaps,
                }
            evidence.append(item["evidence_id"])
            eligible.append(shot)
            if not cached:
                work_checkpoint("excerpts", item["evidence_id"])
            stage(
                f"Reviewing excerpts · {shot_counts(eligible, 'excerpt')} reviewed",
                processed + 1,
                batch_target,
            )
        if stopping.is_set():
            return None
        if evidence:
            completed("Reviewed excerpts", shot_counts(eligible, "excerpt"))
            stage(f"Choosing highlights · {shot_counts(eligible, 'excerpt')}")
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
        candidates = (
            []
            if len(examined) >= 128
            else [
                c
                for c in candidates
                if not any(
                    (c["clip"], c["first"], c["end"]) == (s.clip, s.first, s.end) for s in examined
                )
            ]
        )
    if stopping.is_set():
        return None
    report = {
        "gaps": gaps,
        "stability_methods": methods,
        "focus_methods": focus_methods,
        "task_revisions": video_tasks.revisions(),
        "shake_excluded_frames": shake_frames,
        "soft_excluded_frames": soft_frames,
        "short_focus_frames": short_frames,
        "focus_uncertain_frames": uncertain_frames,
        "focus_unmeasured_ranges": focus_gaps,
        "screened_ranges": len(examined),
        "excluded_ranges": excluded,
        "trimmed_ranges": trimmed,
    }
    if examined and methods.get("analysis_unavailable") == len(examined):
        return {
            "stage": "Camera stability could not be measured on the selected footage.",
            **report,
        }
    if not eligible and focus_gaps and not focus_methods:
        return {
            "stage": "Subject sharpness could not be measured. Check the source files and retry.",
            **report,
        }
    if not eligible and gaps:
        return {"stage": f"No excerpt could be reviewed. {gaps[-1]['reason']}", **report}
    if not eligible:
        return {
            "stage": "The screened footage contains no usable stable range after focus screening.",
            **report,
        }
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
    summary = {
        **catalog_result,
        "shot_reasons": ranked["shot_reasons"],
        **report,
        "additional_frames_needed": ranked["additional_frames_needed"],
    }
    if checkpoint:
        with editor.grant_lock(grant):
            plan = cut.model_dump()
            write_json(
                checkpoint,
                {
                    "scope": scope,
                    "cut": plan,
                    "summary": summary,
                    "checksum": key(scope, plan, summary),
                },
            )
    return render(cut, summary)
