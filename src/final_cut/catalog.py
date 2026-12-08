"""Reusable footage metadata, keyed by original bytes and the editing time grid."""

from __future__ import annotations

import hashlib
import itertools
import json
import shutil
import threading
from collections.abc import Callable, Iterable, Iterator
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any, NamedTuple

from final_cut import catalog_store, media, motion, stability, video_tasks
from final_cut.catalog_store import LIMIT, Exchange, Row, Table
from final_cut.coverage import inventory_ids
from final_cut.editor import Editor, ReelSelectionPendingError, write_json
from final_cut.plan import Clip, Shot, Strict
from final_cut.progress import checkpoint, completed, quantity, shot_counts
from final_cut.protocol import Cut, HighlightReel
from final_cut.screening_revision import motion_revision
from task_library.video import Span, checked_spans


def key(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


def recording_time(fd: int) -> tuple[str | None, str | None]:
    """Preserve only timezone-qualified camera/container times with their provenance."""
    try:
        data = json.loads(
            media.run(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-select_streams",
                    "v:0",
                    "-show_entries",
                    "format_tags=creation_time,com.apple.quicktime.creationdate:stream_tags=creation_time",
                    "-of",
                    "json",
                    *media.source_args(fd),
                ],
                (fd,),
                timeout=10,
            )
        )
    except ValueError:
        return None, None
    tags = data.get("format", {}).get("tags", {})
    streams: list[dict[str, Any]] = data.get("streams", [])
    stream = streams[0].get("tags", {}) if streams else {}
    for label, value in (
        ("quicktime.creationdate", tags.get("com.apple.quicktime.creationdate")),
        ("format.creation_time", tags.get("creation_time")),
        ("video.creation_time", stream.get("creation_time")),
    ):
        if isinstance(value, str):
            try:
                parsed = datetime.fromisoformat(value)
            except ValueError:
                continue
            if parsed.tzinfo is not None:
                return parsed.astimezone(UTC).isoformat(), label
    return None, None


class CatalogStoppedError(Exception):
    pass


class CatalogEdit(Strict):
    header: Row
    cuts: list[Row]


class AssessmentUploads(NamedTuple):
    prepare: Callable[[str, list[Row]], None]
    acknowledge: Callable[[str, list[Row]], None]


ASSESSMENT_UPLOADS: ContextVar[AssessmentUploads | None] = ContextVar(
    "reel_assessment_uploads", default=None
)


class SceneDrafts(NamedTuple):
    load: Callable[[str], Row | None]
    save: Callable[[Row], None]


SCENE_DRAFTS: ContextVar[SceneDrafts | None] = ContextVar("reel_scene_drafts", default=None)


def read_assessment(fields: dict[str, Any], expected: dict[str, Any]) -> tuple[list[Span], str]:
    if any(fields[k] != expected[k] for k in ("sha256", "fps", "first", "end", "task", "revision")):
        raise ValueError("The saved assessment belongs to another range or revision.")
    method = fields["method"]
    if not isinstance(method, str):
        raise ValueError("Invalid assessment method.")
    spans = checked_spans(
        [Span(*r) for r in json.loads(fields["spans"])], expected["first"], expected["end"]
    )
    return spans, method


class FootageCatalog:
    def __init__(
        self,
        editor: Editor,
        grant: str,
        host: str,
        stopping: threading.Event,
        stage: Callable[[str, int, int], None],
    ) -> None:
        self.editor = editor
        self.grant = grant
        self.host = host
        self.stopping = stopping
        self.stage = stage
        self.restored_sweep: motion.MotionSweep | None = None
        self.sources: dict[str, str] = {}
        self.quality: dict[tuple[str, int, int], dict[str, Any]] = {}
        self.revisions = video_tasks.revisions()
        self.scenes: list[tuple[Shot, dict[str, Any]]] = []

    def check(self) -> None:
        self.editor.active(self.grant)
        if self.stopping.is_set():
            raise CatalogStoppedError

    def send(self, request: Exchange) -> dict[str, dict[str, Any]]:
        for attempt in range(3):
            self.check()
            try:
                return catalog_store.exchange(
                    self.host, request, lambda: self.editor.grant_lock(self.grant)
                )
            except catalog_store.CatalogUnavailableError:
                if attempt == 2:
                    raise
                batch = quantity(len(request.lookup or request.insert), "row")
                self.stage(f"Waiting for the footage catalog server · {batch} in this batch", 0, 0)
                if self.stopping.wait(10):
                    raise CatalogStoppedError from None
        raise AssertionError("Unreachable catalog retry state.")

    def save(self, table: Table, rows: Iterable[Row]) -> None:
        for batch in itertools.batched(rows, LIMIT):
            # Identical originals may occur under two names in the same folder.
            distinct = {row.key: row for row in batch}
            self.send(Exchange(table=table, insert=list(distinct.values())))

    def save_assessments(
        self, rows: list[Row]
    ) -> tuple[list[Row], dict[str, tuple[list[Span], str]]]:
        distinct = {row.key: row for row in rows}
        stored = self.send(
            Exchange(table="footage_quality", insert=list(distinct.values()), lookup=list(distinct))
        )
        if stored.keys() != distinct.keys():
            raise catalog_store.CatalogUnavailableError("Incomplete assessment acknowledgment.")
        confirmed = []
        corrections = {}
        for identity, row in distinct.items():
            fields = stored[identity]
            if json.dumps(fields, sort_keys=True) == json.dumps(row.fields, sort_keys=True):
                confirmed.append(row)
            else:
                # Keep the owner's authoritative assessment for this range and revision.
                try:
                    corrections[identity] = read_assessment(fields, row.fields)
                except (TypeError, KeyError, ValueError) as exc:
                    raise catalog_store.CatalogRejectedError("Invalid stored assessment.") from exc
        return confirmed, corrections

    def identify(self, inventory: dict[str, Any]) -> None:
        ids = inventory_ids(inventory)
        clips = self.editor.clips(self.grant)
        project = self.editor.state / self.grant
        # Only the queue's media consumer uses this disposable workspace.
        scratch = project / "catalog-scratch"
        if scratch.is_dir():
            shutil.rmtree(scratch)
        with self.editor.directory(self.grant) as (fd, _):

            def rows() -> Iterator[Row]:
                for i, cid in enumerate(ids):
                    self.check()
                    self.stage(
                        f"Identifying original footage · clip {i + 1} of {len(ids)}", i, len(ids)
                    )
                    clip = clips[cid]
                    cache = project / "source-digests" / cid
                    with media.source(
                        fd, clip.name, clip.fingerprint, clip.source_ctime_ns
                    ) as file:
                        try:
                            digest, recorded, date_source = json.loads(cache.read_bytes())
                            if not isinstance(digest, str) or len(bytes.fromhex(digest)) != 32:
                                raise ValueError("Invalid cached source fingerprint.")
                        except (FileNotFoundError, TypeError, ValueError):
                            hasher = hashlib.sha256()
                            while block := file.read(4 * 1024 * 1024):
                                self.check()
                                hasher.update(block)
                            digest = hasher.hexdigest()
                            file.seek(0)
                            recorded, date_source = recording_time(file.fileno())
                            with (
                                self.editor.grant_lock(self.grant),
                                media.source(fd, clip.name, clip.fingerprint, clip.source_ctime_ns),
                            ):
                                cache.parent.mkdir(exist_ok=True)
                                write_json(
                                    cache,
                                    [digest, recorded, date_source],
                                    recovery=("original_digest", cid),
                                )
                            checkpoint("original_digest", cid)
                    self.sources[cid] = digest
                    yield Row(
                        key=cid,
                        fields={
                            "sha256": digest,
                            "filename": clip.name,
                            "recorded_utc": recorded,
                            "date_source": date_source,
                            "fps": clip.fps,
                            "frames": clip.frames,
                            "source_start": clip.origin,
                            "audio_channels": clip.channels,
                        },
                    )

            self.save("footage_sources", rows())

    def interval(self, shot: Shot, clip: Clip) -> dict[str, Any]:
        return {
            "sha256": self.sources[shot.clip],
            "fps": clip.fps,
            "first": shot.first,
            "end": shot.end,
        }

    def motion_key(self, shot: Shot, clip: Clip) -> str:
        return key("motion-v2", self.interval(shot, clip), motion_revision())

    def restore_motion(self, sweep: motion.MotionSweep) -> None:
        if sweep is self.restored_sweep:
            return
        missing = (
            s for s in sweep.ranges if not ((row := sweep.rows.get(sweep.key(s))) and row.measures)
        )
        checked = restored = 0
        for i, batch in enumerate(itertools.batched(missing, LIMIT)):
            self.stage(
                f"Checking saved measurements · {quantity(i * LIMIT, 'range')} checked, "
                f"{quantity(len(sweep.clips), 'clip')} in folder",
                i * LIMIT,
                0,
            )
            keys = [self.motion_key(s, sweep.clips[s.clip]) for s in batch]
            found = self.send(Exchange(table="footage_motion", lookup=keys))
            checked += len(batch)
            for shot, identity in zip(batch, keys, strict=True):
                if identity in found:
                    fields = found[identity]
                    measures = motion.Measures.model_validate(
                        {name: fields[name] for name in motion.Measures.model_fields}
                    )
                    sweep.rows[sweep.key(shot)] = motion.RangeResult(attempts=1, measures=measures)
                    restored += 1

        if checked:
            completed(
                "Checked saved measurements", f"{restored} of {quantity(checked, 'range')} restored"
            )
        self.restored_sweep = sweep

    def build(self, sweep: motion.MotionSweep) -> dict[str, Any]:
        _, pool, _ = sweep.snapshot()
        for i, batch in enumerate(itertools.batched(pool, LIMIT)):
            self.stage(
                f"Saving motion measurements · {i * LIMIT} of {len(pool)} ranges saved, "
                f"{quantity(len(sweep.clips), 'clip')} in folder",
                i * LIMIT,
                len(pool),
            )
            rows = [
                Row(
                    key=self.motion_key(shot, sweep.clips[shot.clip]),
                    fields={
                        **self.interval(shot, sweep.clips[shot.clip]),
                        **measures.model_dump(),
                        "revision": motion_revision(),
                    },
                )
                for shot, measures in batch
            ]
            self.save("footage_motion", rows)
        completed("Saved motion measurements", quantity(len(pool), "range"))
        for name, label in ((video_tasks.FOCUS, "focus"), (video_tasks.STABILITY, "stability")):
            self.assess(sweep, name, label)
            measured = sum(label in row for row in self.quality.values())
            completed(
                f"Checked {label}",
                f"{measured} of {quantity(len(sweep.ranges), 'range')} measured across "
                f"{quantity(len(sweep.clips), 'clip')}",
            )
        choices = motion.shortlist(pool, limit=len(self.sources))
        self.describe(choices, sweep)
        gaps = (
            {"clip": shot.clip, "first": shot.first, "end": shot.end, "assessment": label}
            for shot in sweep.ranges
            for label in ("focus", "stability")
            if label not in self.quality.get(sweep.key(shot), {})
        )
        return {
            "clips": len(self.sources),
            "motion_ranges": len(pool),
            "quality_ranges": sum(len(row) == 2 for row in self.quality.values()),
            "quality_gaps": 2 * len(sweep.ranges) - sum(len(row) for row in self.quality.values()),
            "quality_gap_examples": list(itertools.islice(gaps, 32)),
            "described_clips": len(self.scenes),
        }

    def assess(self, sweep: motion.MotionSweep, name: str, label: str) -> None:
        native = stability.NativeSession()
        revision = self.revisions[name]
        pending_dir = self.editor.state / self.grant / "catalog-pending"
        pending_dir.mkdir(exist_ok=True)
        done = 0
        positions = {cid: i for i, cid in enumerate(sweep.clips, 1)}
        for batch in itertools.batched(sweep.ranges, LIMIT):
            intervals = [self.interval(s, sweep.clips[s.clip]) for s in batch]
            ids = [key(name, revision, interval) for interval in intervals]
            found = self.send(Exchange(table="footage_quality", lookup=ids))
            pending = []
            for shot, interval, identity in zip(batch, intervals, ids, strict=True):
                self.check()
                done += 1
                self.stage(
                    f"Cataloging {label} · clip {positions[shot.clip]} of {len(positions)}, "
                    f"range {done} of {len(sweep.ranges)}",
                    done - 1,
                    len(sweep.ranges),
                )
                measured = False
                if identity not in found:
                    path = pending_dir / identity
                    if path.exists():
                        fields = json.loads(path.read_bytes())
                    else:
                        try:
                            with media.reply_budget("Footage analysis timed out.", seconds=270):
                                report = video_tasks.run_range(
                                    self.editor, self.grant, name, shot, native, catalog=True
                                )
                        except ReelSelectionPendingError:
                            raise
                        except (OSError, ValueError):
                            self.check()
                            continue
                        fields = {
                            **interval,
                            "task": name,
                            "revision": report["revision"],
                            "method": report["method"],
                            "spans": json.dumps(
                                [[r["first"], r["end"], r["state"]] for r in report["ranges"]],
                                separators=(",", ":"),
                            ),
                        }
                        if video_tasks.reusable_assessment(fields["method"]):
                            with self.editor.grant_lock(self.grant):
                                write_json(path, fields, recovery=(label, identity))
                            measured = True
                    if video_tasks.reusable_assessment(fields["method"]):
                        pending.append(Row(key=identity, fields=fields))
                    found[identity] = fields
                self.quality.setdefault(sweep.key(shot), {})[label] = read_assessment(
                    found[identity], {**interval, "task": name, "revision": revision}
                )
                if measured:
                    checkpoint(label, identity)
            if pending:
                uploads = ASSESSMENT_UPLOADS.get()
                if uploads:
                    uploads.prepare(label, pending)
                confirmed, corrections = self.save_assessments(pending)
                for shot, identity in zip(batch, ids, strict=True):
                    if identity in corrections:
                        self.quality[sweep.key(shot)][label] = corrections[identity]
                if uploads:
                    uploads.acknowledge(label, confirmed)
                else:
                    checkpoint(label, *(row.key for row in confirmed))
            for identity in set(ids):
                (pending_dir / identity).unlink(missing_ok=True)

    def describe(self, choices: list[dict[str, Any]], sweep: motion.MotionSweep) -> None:
        grant = json.loads((self.editor.state / self.grant / "grant.json").read_bytes())
        if grant.get("catalog_notes_host") != self.host or not grant["share_notes"]:
            return
        drafts = SCENE_DRAFTS.get()
        considered = 0
        for batch in itertools.batched(choices, LIMIT):
            shots = [Shot(clip=c["clip"], first=c["first"], end=c["end"]) for c in batch]
            ids = [
                key("scene-v1", self.interval(s, sweep.clips[s.clip]), str(self.editor.model))
                for s in shots
            ]
            found = self.send(Exchange(table="footage_scenes", lookup=ids))
            rows = []
            for shot, identity in zip(shots, ids, strict=True):
                self.check()
                considered += 1
                self.stage(
                    f"Describing representative scenes · excerpt {considered} of {len(choices)} "
                    f"from {quantity(len(self.sources), 'clip')}",
                    considered - 1,
                    len(choices),
                )
                if identity in found:
                    continue
                draft = drafts.load(identity) if drafts else None
                if draft is not None:
                    rows.append(draft)
                    found[identity] = draft.fields
                    continue
                fields = self.interval(shot, sweep.clips[shot.clip])
                try:
                    with (
                        media.reply_budget(media.EXCERPT_TIMEOUT, seconds=270),
                        self.editor.catalog_excerpt(self.grant, shot, analyze=True) as directory,
                    ):
                        notes = json.loads((directory / "notes.json").read_bytes())
                except ReelSelectionPendingError:
                    raise
                except (OSError, ValueError):
                    self.check()
                    continue
                fields["description"] = notes["audiovisual_observation"]
                fields["transcript"] = json.dumps(notes["transcript"], ensure_ascii=False)
                fields["model"] = self.editor.model.name if self.editor.model else ""
                focus = self.quality.get(sweep.key(shot), {}).get("focus")
                fields["people_present"] = (
                    True if focus and focus[1] == "vision_faces_and_subject_detail" else None
                )
                row = Row(key=identity, fields=fields)
                if drafts:
                    drafts.save(row)
                rows.append(row)
                found[identity] = fields
            self.save("footage_scenes", rows)
            self.scenes.extend((s, found[k]) for s, k in zip(shots, ids, strict=True) if k in found)

        completed("Described scenes", shot_counts([s for s, _ in self.scenes], "excerpt"))

    def editorial_candidates(self, seconds: int, brief: str) -> list[dict[str, Any]]:
        """Compare scene notes in bounded groups; watch the nominated ranges before cutting."""
        from fractions import Fraction

        from final_cut.observations import rank

        if self.editor.model is None:
            return []
        pool = self.scenes
        while pool:
            finalists = []
            for i, group in enumerate(itertools.batched(pool, 12)):
                self.stage(
                    f"Comparing scenes · scenes {i * 12 + 1} to {i * 12 + len(group)} "
                    f"of {len(pool)} in this pass",
                    i * 12,
                    len(pool),
                )
                self.check()
                shots = [s for s, _ in group]
                reviews = [
                    {
                        "audiovisual_observation": row["description"],
                        "transcript": json.loads(row["transcript"]),
                    }
                    for _, row in group
                ]
                order = rank(
                    self.editor.model,
                    reviews,
                    shots,
                    round(seconds * Fraction(group[0][1]["fps"])),
                    brief,
                )
                if len(pool) <= 12:
                    completed("Compared scenes", shot_counts([s for s, _ in self.scenes], "scene"))
                    return [shots[i].model_dump() for i, _ in order]
                if order:
                    # Keep each group's suggested first and last beats for the next comparison.
                    finalists.append(group[order[0][0]])
                    if len(order) > 1:
                        finalists.append(group[order[-1][0]])
            pool = finalists
        if self.scenes:
            completed("Compared scenes", shot_counts([s for s, _ in self.scenes], "scene"))
        return []

    def prepare_edit(
        self,
        job: str,
        request: HighlightReel,
        cut: Cut,
        result: dict[str, Any],
        summary: dict[str, Any],
    ) -> CatalogEdit:
        clips = self.editor.clips(self.grant)
        version = result["version"]
        edit = key(job, version)
        rows = []
        for i, (shot, reason) in enumerate(zip(cut.shots, summary["shot_reasons"], strict=True), 1):
            rows.append(
                Row(
                    key=key(edit, i),
                    fields={
                        **self.interval(shot, clips[shot.clip]),
                        "edit": edit,
                        "position": i,
                        "source_clip": shot.clip,
                        "gain_db": shot.gain_db,
                        "fade_in": shot.fade_in,
                        "fade_out": shot.fade_out,
                        "editorial_reason": reason["editorial_reason"],
                    },
                )
            )
        return CatalogEdit(
            cuts=rows,
            header=Row(
                key=edit,
                fields={
                    "version": version,
                    "frames": result["frames"],
                    "fps": clips[cut.shots[0].clip].fps,
                    "shots": len(rows),
                    "target_seconds": request.seconds,
                },
            ),
        )

    def publish_edit(self, edit: CatalogEdit) -> str:
        for i, batch in enumerate(itertools.batched(edit.cuts, LIMIT)):
            self.stage(
                f"Publishing verified edit · {i * LIMIT} of {len(edit.cuts)} shots saved",
                i * LIMIT,
                len(edit.cuts),
            )
            self.save("footage_cuts", batch)
        self.stage(
            f"Publishing verified edit · {len(edit.cuts)} of {len(edit.cuts)} shots saved",
            len(edit.cuts),
            len(edit.cuts),
        )
        # The visible header certifies every cut has committed.
        self.save("footage_edits", [edit.header])
        return edit.header.key

    def spans(self, shot: Shot, label: str) -> tuple[list[Span], str]:
        measured = self.quality.get(motion.MotionSweep.key(shot), {}).get(label)
        if measured is None:
            raise ValueError("This footage range has no assessment.")
        spans, method = measured
        return spans, method
