"""Reusable footage metadata, keyed by original bytes and the editing time grid."""

from __future__ import annotations

import hashlib
import itertools
import json
import shutil
import threading
from collections.abc import Callable, Iterable, Iterator
from contextlib import suppress
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any, NamedTuple

from final_cut import catalog_store, media, motion, stability, video_tasks
from final_cut.catalog_store import LIMIT, Exchange, Row, Table
from final_cut.catalog_store import key as key
from final_cut.coverage import inventory_ids
from final_cut.editor import Editor, ReelSelectionPendingError, write_json
from final_cut.plan import Clip, Shot, Strict
from final_cut.progress import checkpoint, completed, quantity, shot_counts
from final_cut.protocol import Cut, HighlightReel
from final_cut.screening_revision import motion_revision
from task_library.video import Span, checked_spans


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


def encode_ranges(ranges: list[dict[str, Any]]) -> str:
    return json.dumps([[r["first"], r["end"], r["state"]] for r in ranges], separators=(",", ":"))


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
        self.server_motion: set[tuple[str, int, int]] = set()
        self.restored_motion_count = 0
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
        confirmed: list[Row] = []
        corrections: dict[str, tuple[list[Span], str]] = {}
        groups: dict[Table, dict[str, Row]] = {"footage_quality": {}, "footage_local_samples": {}}
        for row in rows:
            table: Table = (
                "footage_local_samples"
                if row.fields.get("confirmation") == "pending"
                else "footage_quality"
            )
            groups[table][row.key] = row
        for table, distinct in groups.items():
            if not distinct:
                continue
            try:
                stored = self.send(
                    Exchange(
                        table=table,
                        insert=list(distinct.values()),
                        lookup=list(distinct),
                        compare_samples=table == "footage_quality"
                        and any("local_sample_hash" in r.fields for r in distinct.values()),
                    )
                )
            except catalog_store.CatalogRejectedError:
                if table == "footage_local_samples":
                    continue
                raise
            if stored.keys() != distinct.keys():
                raise catalog_store.CatalogUnavailableError("Incomplete assessment acknowledgment.")
            for identity, row in distinct.items():
                fields = stored[identity]
                if json.dumps(fields, sort_keys=True) == json.dumps(row.fields, sort_keys=True):
                    confirmed.append(row)
                else:
                    # Preserve owner corrections. An unreadable optional cache entry is a miss.
                    try:
                        corrections[identity] = read_assessment(fields, row.fields)
                    except (TypeError, KeyError, ValueError) as exc:
                        if table == "footage_quality":
                            raise catalog_store.CatalogRejectedError(
                                "Invalid stored assessment."
                            ) from exc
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
        self.server_motion.clear()
        self.restored_motion_count = sum(row.measures is not None for row in sweep.rows.values())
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
                    self.server_motion.add(sweep.key(shot))

        if checked:
            completed(
                "Checked saved measurements", f"{restored} of {quantity(checked, 'range')} restored"
            )
        self.restored_motion_count += restored
        self.restored_sweep = sweep

    def build(self, sweep: motion.MotionSweep) -> dict[str, Any]:
        _, pool, _ = sweep.snapshot()
        unsaved = [(s, m) for s, m in pool if sweep.key(s) not in self.server_motion]
        for i, batch in enumerate(itertools.batched(unsaved, LIMIT)):
            self.stage(
                f"Saving motion measurements · {i * LIMIT} of {len(unsaved)} ranges saved, "
                f"{quantity(len(sweep.clips), 'clip')} in folder",
                i * LIMIT,
                len(unsaved),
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
        if unsaved:
            completed("Saved motion measurements", quantity(len(unsaved), "range"))
        for name, label in ((video_tasks.FOCUS, "focus"), (video_tasks.STABILITY, "stability")):
            self.assess(sweep, name, label)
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

    def measure_quality(
        self,
        shot: Shot,
        expected: dict[str, Any],
        native: stability.NativeSession,
        local_fields: dict[str, Any] | None,
    ) -> tuple[dict[str, Any], dict[str, Any] | None, bool] | None:
        local_expected = {**expected, "task": expected["task"] + ".local"}
        local = None
        if local_fields is not None:
            with suppress(TypeError, KeyError, ValueError):
                local, _ = read_assessment(local_fields, local_expected)
        try:
            with media.reply_budget("Footage analysis timed out.", seconds=270):
                report = video_tasks.run_range(
                    self.editor,
                    self.grant,
                    expected["task"],
                    shot,
                    native,
                    catalog=True,
                    local=local,
                )
        except ReelSelectionPendingError:
            raise
        except (OSError, ValueError):
            self.check()
            return None
        fields = {
            **expected,
            "revision": report["revision"],
            "method": report["method"],
            "spans": encode_ranges(report["ranges"]),
        }
        read_assessment(fields, expected)
        component = None
        if local_fields is None and "local_ranges" in report:
            component = {
                **fields,
                "task": local_expected["task"],
                "confirmation": "pending",
                "spans": encode_ranges(report["local_ranges"]),
            }
            read_assessment(component, local_expected)
        return fields, component, local is not None or bool(report.get("restored"))

    def assess(self, sweep: motion.MotionSweep, name: str, label: str) -> None:
        native = stability.NativeSession()
        revision = self.revisions[name]
        pending_dir = self.editor.state / self.grant / "catalog-pending"
        pending_dir.mkdir(exist_ok=True)
        done = restored = fresh = partial = gaps = unsaved = 0
        positions = {cid: i for i, cid in enumerate(sweep.clips, 1)}

        def counts() -> str:
            result = (
                f"{restored} restored · {fresh} newly measured · {partial} awaiting confirmation"
            )
            if unsaved:
                result += f" · {unsaved} local samples unsaved"
            return result + (f" · {gaps} unavailable" if gaps else "")

        for batch in itertools.batched(sweep.ranges, LIMIT):
            intervals = [self.interval(s, sweep.clips[s.clip]) for s in batch]
            ids = [key(name, revision, interval) for interval in intervals]
            found = self.send(Exchange(table="footage_quality", lookup=list(dict.fromkeys(ids))))
            local_ids = {identity: key("local-samples-v1", identity) for identity in ids}
            missing = [
                local_id for identity, local_id in local_ids.items() if identity not in found
            ]
            try:
                local_rows = (
                    self.send(Exchange(table="footage_local_samples", lookup=missing))
                    if missing
                    else {}
                )
            except catalog_store.CatalogRejectedError:
                # An older paired receiver may only serve the required catalog tables.
                local_rows = {}
            pending: dict[str, Row] = {}
            for shot, interval, identity in zip(batch, intervals, ids, strict=True):
                self.check()
                done += 1
                expected = {**interval, "task": name, "revision": revision}
                local_id = local_ids[identity]
                fields = found.get(identity)
                path = pending_dir / identity
                local_path = pending_dir / local_id
                action = "Checking"
                if fields is not None or path.exists():
                    action = "Restoring"
                elif local_id in local_rows or local_path.exists():
                    action = "Restoring local" if native.unavailable else "Confirming"
                self.stage(
                    f"{action} {label} · clip {positions[shot.clip]} of {len(positions)}, "
                    f"range {done} of {len(sweep.ranges)} · {counts()}",
                    done - 1,
                    len(sweep.ranges),
                )
                reused = True
                if fields is None and path.exists():
                    fields = json.loads(path.read_bytes())
                    pending[identity] = Row(key=identity, fields=fields)
                if fields is None:
                    local_fields = local_rows.get(local_id)
                    if local_fields is None and local_path.exists():
                        try:
                            staged = json.loads(local_path.read_bytes())
                            read_assessment(staged, {**expected, "task": name + ".local"})
                            pending[local_id] = Row(key=local_id, fields=staged)
                            local_fields = staged
                        except (TypeError, KeyError, ValueError):
                            # A damaged staging file can be regenerated from the original.
                            local_fields = None
                    measurement = self.measure_quality(shot, expected, native, local_fields)
                    if measurement is None:
                        gaps += 1
                        continue
                    fields, component, reused = measurement
                    row = None
                    if video_tasks.reusable_assessment(fields["method"]):
                        if local_fields is not None:
                            fields["local_sample_hash"] = key(local_rows.get(local_id))
                        row = Row(key=identity, fields=fields)
                        pending.pop(local_id, None)
                    elif component is not None:
                        row = Row(key=local_id, fields=component)
                    elif not reused and local_fields is not None:
                        # An invalid owner row remains intact. This run used fresh evidence.
                        unsaved += 1
                    if row:
                        with self.editor.grant_lock(self.grant):
                            write_json(pending_dir / row.key, row.fields, recovery=(label, row.key))
                        pending[row.key] = row
                        checkpoint(label, row.key)
                found[identity] = fields
                self.quality.setdefault(sweep.key(shot), {})[label] = read_assessment(
                    fields, expected
                )
                restored += int(reused)
                fresh += int(not reused)
                partial += int(not video_tasks.reusable_assessment(fields["method"]))
            if pending:
                uploads = ASSESSMENT_UPLOADS.get()
                rows = list(pending.values())
                if uploads:
                    uploads.prepare(label, rows)
                confirmed, corrections = self.save_assessments(rows)
                unsaved += len(rows) - len(confirmed) - len(corrections)
                if uploads:
                    uploads.acknowledge(label, confirmed)
                else:
                    checkpoint(label, *(row.key for row in confirmed))
                for shot, identity in zip(batch, ids, strict=True):
                    if local_ids[identity] in corrections:
                        # Reapply the current native evidence to the owner's corrected samples.
                        raise catalog_store.CatalogUnavailableError(
                            "Local assessment changed during upload."
                        )
                    if identity in corrections:
                        previous = self.quality[sweep.key(shot)][label][1]
                        corrected = corrections[identity]
                        partial += int(video_tasks.reusable_assessment(previous)) - int(
                            video_tasks.reusable_assessment(corrected[1])
                        )
                        self.quality[sweep.key(shot)][label] = corrected
            for identity in {*ids, *local_ids.values()}:
                (pending_dir / identity).unlink(missing_ok=True)
        completed(
            f"Checked {label}",
            f"{quantity(done, 'range')} across {quantity(len(positions), 'clip')} · {counts()}",
        )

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
