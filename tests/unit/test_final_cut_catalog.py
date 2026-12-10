"""Folder catalog reuse is independent of the chat and selection handle."""

import hashlib
import threading
from collections import defaultdict
from pathlib import Path
from typing import Any

import pytest

from final_cut import catalog_store, media, motion, video_tasks
from final_cut.catalog import FootageCatalog
from final_cut.catalog_store import Exchange
from final_cut.editor import Editor, write_json
from final_cut.plan import Clip, Shot


def test_catalog_reuses_the_bytes_and_time_grid_across_folder_grants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "originals"
    source.mkdir()
    file = source / "First.mov"
    file.write_bytes(b"one original")
    editor = Editor(tmp_path / "state", 0, tmp_path)
    editor.catalog_host = "paired"
    tables: dict[str, dict[str, Any]] = defaultdict(dict)

    def exchange(host: str, request: Exchange, authorize: Any) -> dict[str, Any]:
        with authorize():
            assert host == "paired"
        for row in request.insert:
            assert tables[request.table].setdefault(row.key, row.fields) == row.fields
        return {k: tables[request.table][k] for k in request.lookup if k in tables[request.table]}

    monkeypatch.setattr(catalog_store, "exchange", exchange)
    measured = []

    def analyze(e: Editor, g: str, name: str, shot: Shot, *args: Any, **kwargs: Any) -> Any:
        measured.append(name)
        return {
            "method": "subject_regions"
            if name == video_tasks.FOCUS
            else "final_cut_tags_and_local_motion",
            "revision": video_tasks.revisions()[name],
            "ranges": [{"first": shot.first, "end": shot.end, "state": "usable"}],
        }

    monkeypatch.setattr(video_tasks, "run_range", analyze)
    for i in range(3):
        if i == 1:
            file = file.rename(source / "Renamed.mov")
        if i == 2:
            file.write_bytes(b"new original")
        gid = editor.select(source)["grant"]
        cid = f"{i:032x}"
        clip = Clip(
            id=cid,
            name=file.name,
            fingerprint=media.fingerprint(file.stat()),
            source_ctime_ns=file.stat().st_ctime_ns,
            fps="10",
            frames=120,
            origin=0,
            width=32,
            height=32,
            channels=0,
        )
        write_json(editor.state / gid / "clips-v3.json", {cid: clip.model_dump()})
        sweep = motion.MotionSweep(editor.state / gid, [clip])
        catalog = FootageCatalog(editor, gid, "paired", threading.Event(), lambda *_: None)
        catalog.identify({"clips": [[cid, 120, 0, 0]]})
        catalog.restore_motion(sweep)
        assert len(sweep.rows) == (2 if i == 1 else 0)
        for shot in sweep.ranges:
            sweep.rows.setdefault(
                sweep.key(shot),
                motion.RangeResult(
                    attempts=1,
                    measures=motion.Measures(
                        video_samples=5,
                        local_motion=1,
                        reversal_pct=0,
                        active_audio_pct=None,
                        high_audio_pct=None,
                    ),
                ),
            )
        counts = catalog.build(sweep)
        assert counts["motion_ranges"] == counts["quality_ranges"] == 2
        assert (
            tables["footage_sources"][cid]["sha256"]
            == hashlib.sha256(file.read_bytes()).hexdigest()
        )
        assert len(measured) == (4 if i < 2 else 8)
        assert catalog.spans(sweep.ranges[0], "focus")[0][0].state == "usable"
    assert len(tables["footage_motion"]) == 4
    assert len(tables["footage_quality"]) == 8
    assert not tables["footage_scenes"]


def test_rejected_catalog_table_cannot_be_selected_by_the_caller() -> None:
    with pytest.raises(ValueError):
        Exchange.model_validate({"table": "highlight_reels", "insert": []})


def test_first_catalog_keeps_the_shipped_whole_folder_measurements(tmp_path: Path) -> None:
    """The pre-catalog worker wrote one checked file per range in this namespace."""
    clip = Clip(
        id="a" * 32,
        name="one.mov",
        fingerprint="example",
        fps="24",
        frames=24,
        width=32,
        height=32,
        channels=0,
        origin=0,
    )
    directory = tmp_path / "motion-v2-f1fbed6fdb1c12fe" / clip.id
    directory.mkdir(parents=True)
    write_json(
        directory / "0-24.json",
        {
            "attempts": 1,
            "measures": {
                "video_samples": 12,
                "local_motion": 2,
                "reversal_pct": 0,
                "active_audio_pct": None,
                "high_audio_pct": None,
            },
        },
    )
    status, rows, gaps = motion.MotionSweep(tmp_path, [clip]).snapshot()
    assert status["analyzed_ranges"] == 1 and rows[0][1].local_motion == 2 and not gaps


def test_catalog_receiver_retries_a_database_disconnect(monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    import sys
    from unittest.mock import Mock

    from sqlalchemy.exc import InterfaceError

    async def disconnected(raw: bytes) -> Any:
        raise InterfaceError(None, None, RuntimeError("Connection was closed."))

    monkeypatch.setattr(catalog_store, "receive", disconnected)
    monkeypatch.setattr(sys, "argv", ["receiver"])
    monkeypatch.setattr(sys, "stdin", Mock(buffer=io.BytesIO(b"{}")))
    with pytest.raises(SystemExit) as caught:
        catalog_store.main()
    assert caught.value.code == 75


def test_catalog_connection_yields_after_persistent_outage(tmp_path: Path) -> None:
    from unittest.mock import Mock, patch

    editor = Editor(tmp_path / "state", 0)
    source = tmp_path / "originals"
    source.mkdir()
    grant = editor.select(source)["grant"]
    stopping = Mock()
    stopping.is_set.return_value = False
    stopping.wait.return_value = False
    catalog = FootageCatalog(editor, grant, "paired", stopping, lambda *_: None)
    # A fourth attempt would still hold the media lock.
    with (
        patch.object(
            catalog_store,
            "exchange",
            side_effect=[
                catalog_store.CatalogUnavailableError(),
                catalog_store.CatalogUnavailableError(),
                catalog_store.CatalogUnavailableError(),
                AssertionError("Media lock still held"),
            ],
        ),
        pytest.raises(catalog_store.CatalogUnavailableError),
    ):
        catalog.send(Exchange(table="footage_motion", lookup=["a" * 32]))


def test_catalog_quality_skips_gaps_and_rechecks_fallbacks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    editor = Editor(tmp_path / "state", 0)
    source = tmp_path / "originals"
    source.mkdir()
    grant = editor.select(source)["grant"]
    catalog = FootageCatalog(editor, grant, "paired", threading.Event(), lambda *_: None)
    clip = Clip(
        id="a" * 32,
        name="one.mov",
        fingerprint="source",
        fps="10",
        frames=250,
        origin=0,
        channels=0,
        width=32,
        height=32,
    )
    sweep = motion.MotionSweep(tmp_path, [clip])
    assert len(sweep.ranges) >= 3
    catalog.sources[clip.id] = "b" * 64
    saved: dict[str, Any] = {}
    attempts = []

    def exchange(req: Exchange) -> dict[str, Any]:
        saved.update((r.key, r.fields) for r in req.insert)
        return {k: saved[k] for k in req.lookup if k in saved}

    monkeypatch.setattr(catalog, "send", exchange)

    def analyze(e: Any, g: str, task: str, s: Shot, *args: Any, **kw: Any) -> Any:
        attempts.append(s)
        if attempts.count(s) == 1 and s == sweep.ranges[0]:
            raise OSError("Unreadable window")
        fallback = attempts.count(s) == 1 and s == sweep.ranges[1]
        return {
            "revision": catalog.revisions[task],
            "method": "local_motion_control_busy"
            if fallback
            else "final_cut_tags_and_local_motion",
            "ranges": [{"first": s.first, "end": s.end, "state": "usable"}],
        }

    monkeypatch.setattr(video_tasks, "run_range", analyze)
    from final_cut.progress import WORK_CHECKPOINT

    credited: set[str] = set()
    token = WORK_CHECKPOINT.set(lambda phase, items: credited.update(items))
    try:
        catalog.assess(sweep, video_tasks.STABILITY, "stability")
        # This adapter returned a fallback verdict without the underlying samples.
        # Only the complete reports can be saved.
        assert credited == set(saved)
    finally:
        WORK_CHECKPOINT.reset(token)
    assert len(saved) == len(sweep.ranges) - 2
    assert catalog.spans(sweep.ranges[1], "stability")[1] == "local_motion_control_busy"
    with pytest.raises(ValueError):
        catalog.spans(sweep.ranges[0], "stability")
    assert not list((editor.state / grant / "catalog-pending").iterdir())
    catalog.assess(sweep, video_tasks.STABILITY, "stability")
    assert len(attempts) == len(sweep.ranges) + 2
    assert len(saved) == len(sweep.ranges)

    credited.clear()
    token = WORK_CHECKPOINT.set(lambda phase, items: credited.update(items))
    try:
        catalog.assess(sweep, video_tasks.STABILITY, "stability")
    finally:
        WORK_CHECKPOINT.reset(token)
    assert not credited

    # A staged result survives a worker exit. Recovery earns credit only once the
    # server acknowledges the previously missing row.
    identity, fields = saved.popitem()
    write_json(editor.state / grant / "catalog-pending" / identity, fields)
    reject_upload = True

    def retry_exchange(req: Exchange) -> dict[str, Any]:
        if reject_upload and req.insert:
            raise InterruptedError
        return exchange(req)

    monkeypatch.setattr(catalog, "send", retry_exchange)
    token = WORK_CHECKPOINT.set(lambda phase, items: credited.update(items))
    try:
        with pytest.raises(InterruptedError):
            catalog.assess(sweep, video_tasks.STABILITY, "stability")
        assert not credited
        reject_upload = False
        catalog.assess(sweep, video_tasks.STABILITY, "stability")
        assert credited == {identity}
    finally:
        WORK_CHECKPOINT.reset(token)


def test_catalog_takes_over_an_idle_existing_sweep_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import Mock

    editor = Editor(tmp_path / "state", 0)
    source = tmp_path / "originals"
    source.mkdir()
    grant = editor.select(source)["grant"]
    catalog = FootageCatalog(editor, grant, "paired", threading.Event(), lambda *_: None)
    directory = editor.state / grant / "snapshot"
    directory.mkdir()
    clip = Clip(
        id="b" * 32,
        name="one.mov",
        fingerprint="file",
        fps="10",
        frames=20,
        origin=0,
        channels=0,
        width=32,
        height=32,
    )
    sweep = motion.MotionSweep(directory, [clip])
    sweep.rows[sweep.key(sweep.ranges[0])] = motion.RangeResult(attempts=3, retry_after=1e12)
    coverage = editor.coverage
    coverage.sweep = sweep
    thread = Mock()
    coverage.thread = thread
    monkeypatch.setattr(
        coverage,
        "still_coverage",
        lambda _: {"status": "complete", "sampled_clips": 1, "report": "snapshot/coverage.json"},
    )
    monkeypatch.setattr(editor, "reviewed_clip_count", lambda *_: 0)
    catalog.sources[clip.id] = "a" * 64
    send = Mock(return_value={})
    monkeypatch.setattr(catalog, "send", send)
    inventory = {"grant": grant, "clips": [{"id": clip.id}]}
    thread.is_alive.return_value = True
    assert coverage.inspect(inventory, restore=catalog.restore_motion)["status"] == (
        "motion_audio_scanning"
    )
    assert not send.called
    thread.is_alive.return_value = False
    for _ in range(2):
        assert (
            coverage.inspect(inventory, restore=catalog.restore_motion)["status"] == "analysis_gaps"
        )
    assert send.call_count == 1


def test_catalog_outage_yields_the_queue_to_another_edit(tmp_path: Path) -> None:
    import time

    from final_cut.jobs import EditJobs
    from final_cut.protocol import Excerpt, HighlightReel

    editor = Editor(tmp_path / "state", 0)
    source = tmp_path / "originals"
    source.mkdir()
    grant = editor.select(source)["grant"]
    editor.catalog_host = "paired"

    def offline(*args: Any) -> Any:
        raise catalog_store.CatalogUnavailableError

    jobs = EditJobs(editor, lambda _: {"evidence_id": "e" * 32}, offline)
    reel = jobs.submit(HighlightReel(operation="highlight_reel", grant=grant, seconds=3))["job"]
    other = jobs.submit(
        Excerpt(operation="excerpt", grant=grant, shot=Shot(clip="c" * 32, first=0, end=1))
    )["job"]
    jobs.thread.start()
    try:
        deadline = time.monotonic() + 5
        while jobs.status(grant, other)["status"] != "complete":
            assert time.monotonic() < deadline
            time.sleep(0.01)
        assert jobs.status(grant, reel)["status"] == "queued"
        assert "pairing" in jobs.status(grant, reel)["stage"]
    finally:
        jobs.close()


def test_full_catalog_backlog_admits_a_local_edit(tmp_path: Path) -> None:
    from final_cut.jobs import EditJobs
    from final_cut.protocol import Excerpt, HighlightReel

    source = tmp_path / "originals"
    source.mkdir()
    editor = Editor(tmp_path / "state", 0)
    editor.catalog_host = "paired"
    grant = editor.select(source)["grant"]
    queue = EditJobs(editor, lambda _: {})
    for seconds in range(1, 16):
        queue.submit(HighlightReel(operation="highlight_reel", seconds=seconds, grant=grant))
    with pytest.raises(ValueError, match="queue"):
        queue.submit(HighlightReel(operation="highlight_reel", seconds=16, grant=grant))
    job = queue.submit(
        Excerpt(operation="excerpt", grant=grant, shot=Shot(clip="a" * 32, first=0, end=1))
    )
    assert job["status"] == "queued"


def test_verified_publication_survives_repeated_worker_stops(tmp_path: Path) -> None:
    from final_cut.catalog import CatalogEdit
    from final_cut.catalog_store import Row
    from final_cut.editor import movie_digest
    from final_cut.jobs import EditJobs
    from final_cut.protocol import HighlightReel

    editor = Editor(tmp_path / "state", 0)
    folder = tmp_path / "raw"
    folder.mkdir()
    grant = editor.select(folder)["grant"]
    editor.catalog_host = "paired"
    version = "a" * 32
    destination = editor.state / grant / version
    destination.mkdir()
    (destination / "preview.mp4").write_bytes(b"preview")
    write_json(destination / "verified.json", movie_digest(destination / "preview.mp4"))
    jobs = EditJobs(editor, lambda _: {})
    job = jobs.submit(HighlightReel(operation="highlight_reel", grant=grant, seconds=3))["job"]
    outcome = {"preview": "private preview", "version": version}
    edit = CatalogEdit(header=Row(key="a" * 64, fields={"version": version}), cuts=[])
    jobs.retain_catalog_edit(job, grant, outcome, edit)
    for _ in range(4):
        assert jobs.update(job, "running", "Saving the verified edit")
        jobs = EditJobs(editor, lambda _: {})
        assert jobs.status(grant, job, public=True)["version"] == version
    assert jobs.pending_catalog_edit(job) == (outcome, edit)


@pytest.mark.parametrize("reel_picker", [True, False])
def test_finished_catalog_survives_an_interrupted_folder_change(
    tmp_path: Path, reel_picker: bool
) -> None:
    from final_cut.jobs import EditJobs
    from final_cut.protocol import HighlightReel

    editor = Editor(tmp_path / "state", 0)
    folder = tmp_path / "raw"
    folder.mkdir()
    grant = editor.select(folder)["grant"]
    editor.catalog_host = "paired"
    tickets = []

    def catalog(*args: Any) -> dict[str, Any]:
        tickets.append(editor.begin_selection(reel=reel_picker))
        return {"catalog": {"clips": 3}}

    jobs = EditJobs(editor, lambda _: {}, catalog)
    job = jobs.submit(
        HighlightReel(operation="highlight_reel", grant=grant, seconds=1, catalog_only=True)
    )["job"]

    def consume(queue: EditJobs) -> None:
        with queue.db() as db:
            row = db.execute("select * from jobs where job=?", (job,)).fetchone()
        queue.process(row)

    consume(jobs)
    assert jobs.status(grant, job)["result"] == {}
    consume(jobs)  # A second attempt while the picker is open must keep the saved result.
    assert jobs.status(grant, job)["status"] == "queued"
    editor.end_selection(tickets[0])
    editor.catalog_host = "replacement-pair"  # A local completion needs no remote dispatch.
    jobs = EditJobs(editor, lambda _: {}, catalog)
    consume(jobs)
    assert len(tickets) == 1
    assert jobs.status(grant, job)["result"] == {"catalog": {"clips": 3}}


def test_repair_requires_the_original_pairing_and_a_retained_publication(tmp_path: Path) -> None:
    from final_cut.jobs import EditJobs
    from final_cut.protocol import HighlightReel, RetryPublication

    folder = tmp_path / "raw"
    folder.mkdir()
    editor = Editor(tmp_path / "state", 0)
    grant = editor.select(folder)["grant"]
    editor.catalog_host = "paired"
    queue = EditJobs(editor, lambda _: {})
    receipt = queue.submit(HighlightReel(operation="highlight_reel", grant=grant, seconds=1))
    job = receipt["job"]
    with pytest.raises(ValueError, match="no verified edit"):
        queue.retry_publication(grant, job)
    editor.catalog_host = "other-pair"
    with pytest.raises(ValueError, match="catalog pairing"):
        queue.retry_publication(grant, job)
    editor.select(folder)
    with pytest.raises(ValueError, match="Folder permission"):
        queue.retry_publication(grant, job)
    with pytest.raises(ValueError):
        RetryPublication.model_validate(
            {"operation": "retry_publication", "grant": grant, "job": "unknown"}
        )


@pytest.mark.parametrize("interruption", ["pruning", "pairing", "picker_dispatch", "picker_ack"])
def test_parked_edit_remains_repairable(tmp_path: Path, interruption: str) -> None:
    from final_cut.catalog import CatalogEdit
    from final_cut.catalog_store import Row
    from final_cut.jobs import EditJobs
    from final_cut.protocol import HighlightReel

    folder = tmp_path / "originals"
    folder.mkdir()
    editor = Editor(tmp_path / "state", 0)
    grant = editor.select(folder)["grant"]
    editor.catalog_host = "original"
    tickets = []

    def publish(*args: Any) -> dict[str, Any]:
        tickets.append(editor.begin_selection())
        if interruption == "picker_dispatch":
            with editor.grant_lock(grant):
                pytest.fail("A pending selection must prevent dispatch.")
        return {**outcome, "catalog_edit": edit.header.key}

    queue = EditJobs(editor, lambda _: {}, publish)
    job = queue.submit(HighlightReel(operation="highlight_reel", grant=grant, seconds=1))["job"]
    edit = CatalogEdit(header=Row(key="a" * 64, fields={"version": "b" * 32}), cuts=[])
    outcome = {"preview": "private preview", "version": "b" * 32}
    queue.retain_catalog_edit(job, grant, outcome, edit)
    with queue.db() as db:
        db.executemany(
            "INSERT INTO jobs(job,grant_id,request,status,stage,done,total,result) "
            "VALUES (?,?,'{}','complete','Done',1,1,'{}')",
            [(f"{i:032x}", grant) for i in range(256)],
        )
        row = db.execute("SELECT * FROM jobs WHERE job=?", (job,)).fetchone()
    if interruption.startswith("picker"):
        queue.process(row)
        editor.end_selection(tickets[0])
    elif interruption == "pairing":
        editor.catalog_host = "different"
        queue.process(row)
        editor.catalog_host = "original"
    else:
        queue.update(job, "gaps", "Repair the receiver")
    assert queue.status(grant, job, public=True)["version"] == outcome["version"]
    assert queue.retry_publication(grant, job) == {"status": "queued"}
    assert queue.pending_catalog_edit(job) == (outcome, edit)
    queue.update(
        job, "complete", "Preview ready", result={**outcome, "catalog_edit": edit.header.key}
    )
    assert queue.status(grant, job)["status"] == "complete"
    with queue.db() as db:
        assert db.execute("SELECT count(*) FROM jobs").fetchone()[0] == 256


def test_outstanding_repair_limit_preserves_existing_edits(tmp_path: Path) -> None:
    import json

    from final_cut.jobs import EditJobs
    from final_cut.protocol import HighlightReel

    folder = tmp_path / "raw"
    folder.mkdir()
    editor = Editor(tmp_path / "state", 0)
    grant = editor.select(folder)["grant"]
    editor.catalog_host = "paired"
    queue = EditJobs(editor, lambda _: {})
    payload = json.dumps(
        {
            "_catalog_publication": {
                "header": {"key": "a" * 64, "fields": {"version": "b" * 32}},
                "cuts": [],
            },
            "version": "b" * 32,
            "preview": "private",
        }
    )
    with queue.db() as db:
        db.executemany(
            "INSERT INTO jobs(job,grant_id,catalog_host,request,status,stage,done,total,result) "
            "VALUES (?,?,'paired','{}','gaps','Repair required',1,1,?)",
            [(f"{i:032x}", grant, payload) for i in range(256)],
        )
    request = HighlightReel(operation="highlight_reel", grant=grant, seconds=3)
    with pytest.raises(ValueError, match="Repair pending"):
        queue.submit(request)
    assert queue.submit(request.model_copy(update={"catalog_only": True}))["status"] == "queued"
    assert queue.retry_publication(grant, "0" * 32)["status"] == "queued"


def test_restored_ranges_count_each_copy_of_identical_footage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import Mock

    from final_cut.progress import STEP_RECORDER

    clip = Clip(
        id="1" * 32,
        name="one.mov",
        fingerprint="one",
        fps="24",
        frames=24,
        origin=0,
        channels=0,
        width=32,
        height=32,
    )
    clips = [clip, clip.model_copy(update={"id": "2" * 32, "name": "copy.mov"})]
    sweep = motion.MotionSweep(tmp_path, clips)
    catalog = FootageCatalog(
        Editor(tmp_path / "state", 0), "grant", "paired", threading.Event(), Mock()
    )
    catalog.sources = {c.id: "a" * 64 for c in clips}
    identity = catalog.motion_key(sweep.ranges[0], clip)
    measures = motion.Measures(
        video_samples=5, local_motion=1, reversal_pct=0, active_audio_pct=None, high_audio_pct=None
    )
    monkeypatch.setattr(catalog, "send", Mock(return_value={identity: measures.model_dump()}))
    record = Mock()
    token = STEP_RECORDER.set(record)
    try:
        catalog.restore_motion(sweep)
    finally:
        STEP_RECORDER.reset(token)
    assert len(sweep.rows) == 2
    record.assert_called_once_with("Checked saved measurements", "2 of 2 ranges restored")


@pytest.mark.parametrize("failure", ["history", "publication_progress"])
def test_acknowledged_catalog_edit_survives_activity_write_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    from unittest.mock import Mock

    from final_cut.catalog import CatalogEdit
    from final_cut.catalog_store import Row
    from final_cut.jobs import EditJobs
    from final_cut.progress import completed
    from final_cut.protocol import HighlightReel
    from final_cut.reel import ReelStage

    folder = tmp_path / "originals"
    folder.mkdir()
    editor = Editor(tmp_path / "state", 0)
    grant = editor.select(folder)["grant"]
    editor.catalog_host = "paired"
    edit = CatalogEdit(header=Row(key="a" * 64, fields={}), cuts=[Row(key="b" * 64, fields={})])
    catalog = FootageCatalog(editor, grant, "paired", threading.Event(), Mock())
    save = Mock()
    monkeypatch.setattr(catalog, "save", save)

    def publish(
        request: HighlightReel, job: str, stage: ReelStage, stopping: threading.Event
    ) -> dict[str, Any]:
        catalog.stage = stage
        completed("Verified preview", "1 shot from 1 clip")
        outcome = {
            "preview": "verified",
            "version": "c" * 32,
            "selected_shots": 1,
            "selected_clips": 1,
        }
        queue.retain_catalog_edit(job, grant, outcome, edit)
        retained = queue.status(grant, job)
        assert retained["completed_steps"] == [
            {"title": "Verified preview", "detail": "1 shot from 1 clip"}
        ]
        assert "_pending_steps" not in retained["result"]
        return {**outcome, "catalog_edit": catalog.publish_edit(edit)}

    queue = EditJobs(editor, lambda _: {}, publish)
    job = queue.submit(HighlightReel(operation="highlight_reel", grant=grant, seconds=1))["job"]
    with queue.db() as db:
        if failure == "history":
            db.execute("""CREATE TRIGGER fail_activity BEFORE INSERT ON completed_steps
                BEGIN SELECT RAISE(ABORT, 'Activity write failed'); END""")
        else:
            db.execute("""CREATE TRIGGER fail_activity BEFORE UPDATE OF stage ON jobs
                WHEN NEW.stage='Publishing verified edit · 1 of 1 shots saved'
                BEGIN SELECT RAISE(ABORT, 'Activity write failed'); END""")
        row = db.execute("SELECT * FROM jobs WHERE job=?", (job,)).fetchone()
    queue.process(row)
    assert save.call_args_list[-1].args == ("footage_edits", [edit.header])
    receipt = EditJobs(editor, lambda _: {}).status(grant, job, public=True)
    assert receipt["status"] == "complete"
    assert receipt["completed_steps"] == [
        {"title": "Verified preview", "detail": "1 shot from 1 clip"},
        {"title": "Published edit", "detail": "1 shot"},
    ]


@pytest.mark.parametrize("footage", ["unchanged", "replacement", "alternating"])
def test_assessment_restarts_distinguish_new_ranges_from_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, footage: str
) -> None:
    import sqlite3
    from contextlib import closing

    from final_cut.jobs import EditJobs
    from final_cut.protocol import HighlightReel

    editor = Editor(tmp_path / "state", 0)
    source = tmp_path / "originals"
    source.mkdir()
    grant = editor.select(source)["grant"]
    clip = Clip(
        id="a" * 32,
        name="one.mov",
        fingerprint="source",
        fps="10",
        frames=600,
        origin=0,
        channels=0,
        width=32,
        height=32,
    )
    sweep = motion.MotionSweep(tmp_path, [clip])
    request = HighlightReel(operation="highlight_reel", grant=grant, seconds=1)
    catalog = FootageCatalog(editor, grant, "paired", threading.Event(), lambda *_: None)
    catalog.sources[clip.id] = "b" * 64
    monkeypatch.setattr(catalog, "send", lambda _: {})

    def measure(e: Editor, g: str, name: str, shot: Shot, *args: Any, **kwargs: Any) -> Any:
        return {
            "method": "final_cut_tags_and_local_motion",
            "revision": catalog.revisions[name],
            "ranges": [{"first": shot.first, "end": shot.end, "state": "usable"}],
        }

    monkeypatch.setattr(video_tasks, "run_range", measure)

    class WorkerExitError(Exception):
        pass

    snapshot = tmp_path / "crash.sqlite3"

    def assess(req: HighlightReel, job: str, stage: Any, stop: threading.Event) -> None:
        def report(text: str, done: int, total: int) -> None:
            stage(text, done, total)
            if done == stop_after:
                # Capture the exact durable state before any shutdown cleanup runs.
                with queue.db() as db, closing(sqlite3.connect(snapshot)) as saved:
                    db.backup(saved)
                raise WorkerExitError

        catalog.stage = report
        catalog.assess(sweep, video_tasks.STABILITY, "stability")

    queue = EditJobs(editor, lambda _: {}, assess)
    job = queue.submit(request)["job"]
    attempts = [(1, "queued"), (2, "queued"), (3, "queued"), (3, "queued"), (3, "failed")]
    if footage == "replacement":
        attempts.insert(0, (4, "queued"))
    elif footage == "alternating":
        attempts = [(1, "queued"), (1, "queued"), (1, "queued"), (1, "failed")]
    for attempt, (stop_after, expected) in enumerate(attempts):
        if (footage == "replacement" and attempt >= 1) or (
            footage == "alternating" and attempt % 2
        ):
            replacement = clip.model_copy(update={"id": "c" * 32, "fingerprint": "replacement"})
            sweep = motion.MotionSweep(tmp_path / "replacement", [replacement])
            catalog.sources = {replacement.id: "d" * 64}
        else:
            sweep = motion.MotionSweep(tmp_path, [clip])
            catalog.sources = {clip.id: "b" * 64}
        with pytest.raises(WorkerExitError):
            queue.run(job, request, 0, {})
        with closing(sqlite3.connect(snapshot)) as saved, queue.db() as db:
            saved.backup(db)
        queue = EditJobs(editor, lambda _: {}, assess)
        assert queue.status(grant, job)["status"] == expected, f"Restart after {stop_after} ranges"


def test_replaying_cached_original_before_batch_ack_keeps_restart_budget(tmp_path: Path) -> None:
    from final_cut.progress import WORK_CHECKPOINT

    source = tmp_path / "originals"
    source.mkdir()
    file = source / "First.mov"
    file.write_bytes(b"original")
    editor = Editor(tmp_path / "state", 0)
    grant = editor.select(source)["grant"]
    cid = "a" * 32
    clip = Clip(
        id=cid,
        name=file.name,
        fingerprint=media.fingerprint(file.stat()),
        source_ctime_ns=file.stat().st_ctime_ns,
        fps="10",
        frames=120,
        origin=0,
        width=32,
        height=32,
        channels=0,
    )
    write_json(editor.state / grant / "clips-v3.json", {cid: clip.model_dump()})
    cache = editor.state / grant / "source-digests"
    cache.mkdir()
    write_json(cache / cid, [hashlib.sha256(file.read_bytes()).hexdigest(), None, None])

    def interrupt(text: str, done: int, total: int) -> None:
        if done == 1:
            raise InterruptedError("Worker stopped before the second original")

    catalog = FootageCatalog(editor, grant, "paired", threading.Event(), interrupt)
    recorded = []
    token = WORK_CHECKPOINT.set(lambda *args: recorded.append(args))
    try:
        for suffix in ["b", "c", "d"]:
            with pytest.raises(InterruptedError):
                catalog.identify({"clips": [[cid], [suffix * 32]]})
    finally:
        WORK_CHECKPOINT.reset(token)
    assert recorded == []


@pytest.mark.parametrize("server_committed", [True, False])
def test_scene_survives_worker_exit_during_catalog_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, server_committed: bool
) -> None:
    import contextlib
    import json

    from final_cut.jobs import EditJobs
    from final_cut.protocol import HighlightReel

    editor = Editor(tmp_path / "state", 0)
    source = tmp_path / "originals"
    source.mkdir()
    grant = editor.select(source)["grant"]
    folder = editor.state / grant
    config = json.loads((folder / "grant.json").read_bytes())
    write_json(
        folder / "grant.json", {**config, "catalog_notes_host": "paired", "share_notes": True}
    )
    clip = Clip(
        id="a" * 32,
        name="one.mov",
        fingerprint="source",
        fps="10",
        frames=60,
        origin=0,
        channels=0,
        width=32,
        height=32,
    )
    sweep = motion.MotionSweep(folder, [clip])
    shot = sweep.ranges[0]
    catalog = FootageCatalog(editor, grant, "paired", threading.Event(), lambda *_: None)
    catalog.sources[clip.id] = "b" * 64
    notes = tmp_path / "notes"
    notes.mkdir()
    write_json(notes / "notes.json", {"audiovisual_observation": "Wide shot", "transcript": []})
    analyses = []

    @contextlib.contextmanager
    def analyze(*args: Any, **kwargs: Any) -> Any:
        analyses.append(shot)
        yield notes

    monkeypatch.setattr(editor, "catalog_excerpt", analyze)
    uploads = []
    saved: dict[str, Any] = {}

    def exchange(req: Exchange) -> dict[str, Any]:
        if req.insert:
            uploads.append(req.insert)
            if server_committed or len(uploads) > 1:
                saved.update((row.key, row.fields) for row in req.insert)
            if len(uploads) == 1:
                raise InterruptedError
        return {identity: saved[identity] for identity in req.lookup if identity in saved}

    monkeypatch.setattr(catalog, "send", exchange)

    def describe(*args: Any) -> dict[str, Any]:
        catalog.describe([shot.model_dump()], sweep)
        return {"catalog": {"clips": 1}}

    request = HighlightReel(operation="highlight_reel", grant=grant, seconds=1, catalog_only=True)
    queue = EditJobs(editor, lambda _: {}, describe)
    job = queue.submit(request)["job"]
    # The worker has one attempt left before startup marks the job failed.
    with queue.db() as db:
        db.execute("INSERT INTO interruptions VALUES (?,0,2)", (job,))
    with pytest.raises(InterruptedError):
        queue.run(job, request, 0, {})
    queue = EditJobs(editor, lambda _: {}, describe)
    assert queue.status(grant, job)["status"] == "queued"
    queue.run(job, request, 0, {})
    assert queue.status(grant, job)["status"] == "complete"
    assert analyses == [shot]
    assert len(uploads) == (1 if server_committed else 2)
    assert uploads[-1] == uploads[0]


@pytest.mark.parametrize("phase", ["original_digest", "excerpts"])
@pytest.mark.parametrize(
    "publication", ["new", "already_cached", "before_rename", "no_recovery_dir"]
)
def test_recovery_attributes_just_published_files_to_the_producing_reel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str, publication: str
) -> None:
    from final_cut.jobs import EditJobs
    from final_cut.protocol import HighlightReel

    source = tmp_path / "originals"
    source.mkdir()
    original = source / "test.mov"
    original.write_bytes(b"test footage")
    editor = Editor(tmp_path / "state", 0)
    grant = editor.select(source)["grant"]
    clip = Clip(
        id="a" * 32,
        name=original.name,
        fingerprint=media.fingerprint(original.stat()),
        source_ctime_ns=original.stat().st_ctime_ns,
        fps="10",
        frames=60,
        origin=0,
        width=32,
        height=32,
        channels=0,
    )
    write_json(editor.state / grant / "clips-v3.json", {clip.id: clip.model_dump()})
    shot = Shot(clip=clip.id, first=0, end=10)
    catalog = FootageCatalog(editor, grant, "paired", threading.Event(), lambda *_: None)
    monkeypatch.setattr(catalog, "send", lambda req: {})
    monkeypatch.setattr("final_cut.catalog.recording_time", lambda *_: (None, None))

    def make_excerpt(fd: int, clip: Clip, shot: Shot, work: Path, **kwargs: Any) -> None:
        write_json(work / "range.json", shot.model_dump())
        write_json(work / "notes.json", {})
        (work / "excerpt.mp4").write_bytes(b"fixture")

    monkeypatch.setattr(editor, "_write_excerpt", make_excerpt)

    def publish() -> None:
        if phase == "original_digest":
            catalog.identify({"clips": [[clip.id]]})
        else:
            editor.excerpt(grant, shot, analyze=True)

    if publication == "no_recovery_dir":
        # A file from a prior installation makes the separate marker subtree unusable.
        (editor.state / "reel-recovery").write_text("occupied")
    if publication == "already_cached":
        publish()
    elif publication == "before_rename":
        from final_cut.recovery import link_before_publication

        def interrupt_after_link(phase: str, item: str, prepared: Path) -> None:
            link_before_publication(phase, item, prepared)
            raise InterruptedError

        monkeypatch.setattr("final_cut.editor.link_before_publication", interrupt_after_link)

    def interrupted_checkpoint(*args: Any) -> None:
        raise InterruptedError

    monkeypatch.setattr("final_cut.catalog.checkpoint", interrupted_checkpoint)

    def build(*args: Any) -> None:
        publish()
        raise InterruptedError

    request = HighlightReel(operation="highlight_reel", grant=grant, seconds=1)
    queue = EditJobs(editor, lambda _: {}, build)
    job = queue.submit(request)["job"]
    with queue.db() as db:
        db.execute("INSERT INTO interruptions VALUES (?,0,2)", (job,))
    with pytest.raises(InterruptedError):
        queue.run(job, request, 0, {})
    queue = EditJobs(editor, lambda _: {})
    published = publication in {"new", "no_recovery_dir"}
    assert queue.status(grant, job)["status"] == ("queued" if published else "failed")
    if published:
        with queue.db() as db:
            assert (
                db.execute("SELECT count FROM interruptions WHERE job=?", (job,)).fetchone()[0] == 1
            )


def test_pending_assessment_acknowledgment_survives_worker_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    from final_cut.catalog import key
    from final_cut.jobs import EditJobs
    from final_cut.protocol import HighlightReel

    editor = Editor(tmp_path / "state", 0)
    source = tmp_path / "originals"
    source.mkdir()
    grant = editor.select(source)["grant"]
    editor.catalog_host = "paired"
    choice = HighlightReel(operation="highlight_reel", grant=grant, seconds=1, catalog_only=True)
    catalog = FootageCatalog(editor, grant, "paired", threading.Event(), lambda *_: None)
    clip = Clip(
        id="a" * 32,
        name="one.mov",
        fingerprint="source",
        fps="10",
        frames=15,
        origin=0,
        channels=0,
        width=32,
        height=32,
    )
    catalog.sources[clip.id] = "b" * 64
    sweep = motion.MotionSweep(editor.state / grant, [clip])
    shot = sweep.ranges[0]
    interval = catalog.interval(shot, clip)
    task = video_tasks.STABILITY
    revision = catalog.revisions[task]
    identity = key(task, revision, interval)
    fields = {
        **interval,
        "task": task,
        "revision": revision,
        "method": "final_cut_tags_and_local_motion",
        "spans": json.dumps([[shot.first, shot.end, "usable"]]),
    }
    staged = editor.state / grant / "catalog-pending" / identity
    staged.parent.mkdir()
    write_json(staged, fields)
    received: dict[str, Any] = {}
    sent = []

    def send(cat: FootageCatalog, req: Exchange) -> dict[str, Any]:
        if req.insert:
            received.update((r.key, r.fields) for r in req.insert)
            sent.append(req.insert)
            if len(sent) == 1:
                raise InterruptedError
        return {k: received[k] for k in req.lookup if k in received}

    monkeypatch.setattr(FootageCatalog, "send", send)

    def build(*args: Any) -> dict[str, Any]:
        catalog.assess(sweep, task, "stability")
        return {"catalog": {"clips": 1}}

    queue = EditJobs(editor, lambda _: {}, build)
    job = queue.submit(choice)["job"]
    with queue.db() as db:
        db.execute("INSERT INTO interruptions VALUES (?,0,2)", (job,))
    with pytest.raises(InterruptedError):
        queue.run(job, choice, 0, {})
    queue = EditJobs(editor, lambda _: {}, build)
    assert queue.status(grant, job)["status"] == "queued"
    with queue.db() as db:
        row = db.execute("SELECT * FROM jobs WHERE job=?", (job,)).fetchone()
    queue.process(row)
    assert queue.status(grant, job)["status"] == "complete"
    assert received == {identity: fields}
    assert len(sent) == 2 and sent[0] == sent[1]
    with queue.db() as db:
        assert db.execute("SELECT count(*) FROM pending_assessment_uploads").fetchone()[0] == 0


def test_quality_upload_rejects_an_invalid_conflicting_committed_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from final_cut.catalog_store import CatalogRejectedError, Row

    editor = Editor(tmp_path / "state", 0)
    catalog = FootageCatalog(editor, "a" * 32, "paired", threading.Event(), lambda *_: None)
    row = Row(key="b" * 64, fields={"method": "new"})
    monkeypatch.setattr(catalog, "send", lambda req: {row.key: {"method": "existing"}})
    with pytest.raises(CatalogRejectedError):
        catalog.save_assessments([row])


def test_three_interrupted_assessment_replays_release_the_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from final_cut.catalog_store import Row
    from final_cut.jobs import EditJobs
    from final_cut.protocol import HighlightReel

    class WorkerExitError(BaseException):
        pass

    def exit_during_upload(*args: Any) -> Any:
        raise WorkerExitError

    monkeypatch.setattr(FootageCatalog, "send", exit_during_upload)
    editor = Editor(tmp_path / "state", 0)
    source = tmp_path / "source"
    source.mkdir()
    grant = editor.select(source)["grant"]
    editor.catalog_host = "paired"
    queue = EditJobs(editor, lambda _: {})
    request = HighlightReel(operation="highlight_reel", grant=grant, seconds=1, catalog_only=True)
    job = queue.submit(request)["job"]
    other = queue.submit(request.model_copy(update={"seconds": 2}))["job"]
    queue.update(job, "running", "Saving assessments")
    queue.prepare_assessment_upload(job, "focus", [Row(key="a" * 64, fields={"method": "new"})])
    for _ in range(3):
        queue = EditJobs(editor, lambda _: {})
        with queue.db() as db:
            row = db.execute("SELECT * FROM jobs WHERE job=?", (job,)).fetchone()
        assert row["status"] == "queued"
        with pytest.raises(WorkerExitError):
            queue.process(row)
    queue = EditJobs(editor, lambda _: {})
    assert queue.status(grant, job)["status"] == "failed"
    assert queue.status(grant, other)["status"] == "queued"


def test_mixed_quality_upload_uses_owner_correction_and_credits_matching_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    from final_cut.catalog import ASSESSMENT_UPLOADS, AssessmentUploads

    editor = Editor(tmp_path / "state", 0)
    source = tmp_path / "originals"
    source.mkdir()
    grant = editor.select(source)["grant"]
    clip = Clip(
        id="a" * 32,
        name="one.mov",
        fingerprint="source",
        fps="10",
        frames=120,
        origin=0,
        channels=0,
        width=32,
        height=32,
    )
    catalog = FootageCatalog(editor, grant, "paired", threading.Event(), lambda *_: None)
    catalog.sources[clip.id] = "b" * 64
    sweep = motion.MotionSweep(editor.state / grant, [clip])
    first, second = sweep.ranges
    task = video_tasks.STABILITY
    method = "final_cut_tags_and_local_motion"

    def measure(*args: Any, **kwargs: Any) -> Any:
        shot = args[3]
        return {
            "method": method,
            "revision": catalog.revisions[task],
            "ranges": [{"first": shot.first, "end": shot.end, "state": "usable"}],
        }

    def send(req: Exchange) -> dict[str, Any]:
        if not req.insert:
            return {}
        corrected, accepted = req.insert
        return {
            corrected.key: {
                **corrected.fields,
                "spans": json.dumps([[first.first, first.end, "excluded"]]),
            },
            accepted.key: accepted.fields,
        }

    monkeypatch.setattr(video_tasks, "run_range", measure)
    monkeypatch.setattr(catalog, "send", send)
    staged: list[Any] = []
    credited: list[Any] = []
    token = ASSESSMENT_UPLOADS.set(
        AssessmentUploads(
            lambda label, rows: staged.extend(rows), lambda label, rows: credited.extend(rows)
        )
    )
    try:
        catalog.assess(sweep, task, "stability")
    finally:
        ASSESSMENT_UPLOADS.reset(token)
    assert catalog.spans(first, "stability")[0][0].state == "excluded"
    assert catalog.spans(second, "stability")[0][0].state == "usable"
    assert len(staged) == 2 and credited == staged[1:]


@pytest.mark.parametrize("task", [video_tasks.STABILITY, video_tasks.FOCUS])
def test_catalog_retains_local_evidence_until_native_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, task: str
) -> None:
    from contextlib import nullcontext

    from final_cut import stability
    from task_library.video import Span
    from task_library.video.subject_sharpness import task as sharpness

    source = tmp_path / "footage"
    source.mkdir()
    original = source / "one.mov"
    original.write_bytes(b"same verified recording")
    editor = Editor(tmp_path / "state", 0)
    rows: dict[str, Any] = {}
    measurements = []
    native_calls: list[str | int] = []
    attempt: int
    steps: dict[str, str] = {}
    label = "focus" if task == video_tasks.FOCUS else "stability"

    def exchange(request: Exchange) -> dict[str, Any]:
        for row in request.insert:
            rows.setdefault(row.key, row.fields)
        return {k: rows[k] for k in request.lookup if k in rows}

    def picture(proxy: Any, shot: Shot, fps: Any) -> list[Span]:
        measurements.append("local")
        return [Span(shot.first, shot.end, "usable")]

    def classify(frame: Any, face: Any) -> Any:
        measurements.append("face" if face else "local")
        return "excluded" if face else "usable"

    def native(state: Any, proxy: Any, clip: Clip, shot: Shot, session: Any) -> list[Shot]:
        native_calls.append(shot.clip)
        if attempt < 3:
            session.unavailable = "local_motion_accessibility_unconfirmed"
            raise ValueError("Accessibility unavailable")
        return [shot.model_copy(update={"first": 5})]

    def faces(raw: bytes, w: int, h: int, count: int) -> Any:
        native_calls.append(count)
        return () if attempt < 3 else ((1, 1, 10, 10),) * 2 + (None,) * (count - 2)

    monkeypatch.setattr(stability, "picture_spans", picture)
    monkeypatch.setattr(stability, "guarded_ranges", native)
    monkeypatch.setattr(stability, "FCPTOOL", original)

    def excerpt(*args: Any, **kwargs: Any) -> Any:
        assert attempt != 1, "Built an unnecessary stability proxy"
        return nullcontext(tmp_path)

    def decode(*args: Any, **kwargs: Any) -> bytes:
        assert attempt != 1, "Decoded frames with no detector to retry"
        return bytes(kwargs["max_bytes"])

    monkeypatch.setattr(editor, "catalog_excerpt", excerpt)
    monkeypatch.setattr(video_tasks, "_decode", decode)
    monkeypatch.setattr(video_tasks, "faces", faces)
    monkeypatch.setattr(video_tasks, "face_detector_available", lambda: attempt != 1)
    monkeypatch.setattr(sharpness, "classify", classify)
    monkeypatch.setattr("final_cut.catalog.completed", steps.__setitem__)

    for attempt in range(5):
        if attempt == 1:
            monkeypatch.setattr(stability, "FCPTOOL", tmp_path / "unavailable")
        else:
            monkeypatch.setattr(stability, "FCPTOOL", original)
        grant = editor.select(source)["grant"]
        cid = f"{attempt:032x}"
        clip = Clip(
            id=cid,
            name=original.name,
            fingerprint=media.fingerprint(original.stat()),
            fps="6",
            frames=12,
            origin=0,
            channels=0,
            width=32,
            height=32,
        )
        write_json(editor.state / grant / "clips-v3.json", {cid: clip.model_dump()})
        sweep = motion.MotionSweep(editor.state / grant, [clip])
        catalog = FootageCatalog(editor, grant, "paired", threading.Event(), lambda *_: None)
        catalog.sources[cid] = hashlib.sha256(original.read_bytes()).hexdigest()
        monkeypatch.setattr(catalog, "send", exchange)
        catalog.assess(sweep, task, label)
        assert rows, "The first catalog discarded the local measurement"
        assert measurements.count("local") == (12 if label == "focus" else 1)
        assert measurements.count("face") == (2 if label == "focus" and attempt >= 3 else 0)
        assert len(native_calls) == [1, 1, 2, 3, 3][attempt]
        spans, method = catalog.spans(sweep.ranges[0], label)
        assert spans[0].state == ("usable" if attempt < 3 else "excluded")
        assert video_tasks.reusable_assessment(method) == (attempt >= 3)
        detail = steps[f"Checked {label}"]
        assert f"{int(attempt != 0)} restored" in detail
        assert f"{int(attempt == 0)} newly measured" in detail
        assert f"{int(attempt < 3)} awaiting confirmation" in detail


def test_partial_measurement_upgrade_restores_the_shipped_assessment_keys() -> None:
    assert video_tasks.revisions() == {
        video_tasks.FOCUS: "0d259a34ece7949183a77408301f92e35ab61dad5f7686265c053efdce1f2545",
        video_tasks.STABILITY: "0019d5a7886d895686c1707e4c4e2013350ed6061a299c6498288d6c1c1752c2",
    }


@pytest.mark.parametrize("failure", ["full", "malformed", "damaged_staging"])
def test_optional_local_samples_cannot_prevent_a_quality_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    from final_cut.catalog import key

    editor = Editor(tmp_path / "state", 0)
    folder = tmp_path / "originals"
    folder.mkdir()
    grant = editor.select(folder)["grant"]
    clip = Clip(
        id="a" * 32,
        name="one.mov",
        fingerprint="source",
        fps="10",
        frames=120,
        origin=0,
        channels=0,
        width=32,
        height=32,
    )
    sweep = motion.MotionSweep(tmp_path, [clip])
    catalog = FootageCatalog(editor, grant, "paired", threading.Event(), lambda *_: None)
    catalog.sources[clip.id] = "b" * 64
    task = video_tasks.STABILITY
    shots = sweep.ranges
    ids = [key(task, catalog.revisions[task], catalog.interval(s, clip)) for s in shots]
    local_id = key("local-samples-v1", ids[0])
    saved: dict[str, Any] = {}
    if failure == "malformed":
        saved[local_id] = {"spans": "not json"}
    if failure == "damaged_staging":
        staged = editor.state / grant / "catalog-pending" / local_id
        staged.parent.mkdir()
        staged.write_text("{")
    measured = []

    def exchange(req: Exchange) -> dict[str, Any]:
        for row in req.insert:
            assert req.table == (
                "footage_local_samples" if row.key == local_id else "footage_quality"
            )
        if failure == "full" and any(r.key == local_id for r in req.insert):
            raise catalog_store.CatalogRejectedError("No more local sample storage")
        saved.update((r.key, r.fields) for r in req.insert)
        return {k: saved[k] for k in req.lookup if k in saved}

    def analyze(e: Any, g: str, name: str, shot: Shot, *args: Any, **kwargs: Any) -> Any:
        assert kwargs["local"] is None
        measured.append(shot)
        ranges = [{"first": shot.first, "end": shot.end, "state": "usable"}]
        if shot == shots[0]:
            return {
                "revision": catalog.revisions[name],
                "method": "local_motion",
                "ranges": ranges,
                "local_ranges": ranges,
            }
        return {
            "revision": catalog.revisions[name],
            "method": "final_cut_tags_and_local_motion",
            "ranges": ranges,
        }

    monkeypatch.setattr(catalog, "send", exchange)
    monkeypatch.setattr(video_tasks, "run_range", analyze)
    catalog.assess(sweep, task, "stability")
    assert measured == shots and ids[1] in saved
    assert catalog.spans(shots[0], "stability")[1] == "local_motion"
    if failure == "malformed":
        assert saved[local_id] == {"spans": "not json"}


@pytest.mark.parametrize("foreign_key", [False, True])
@pytest.mark.parametrize("guarded", [False, True])
def test_catalog_transport_accepts_conflicts_only_for_submitted_quality_rows(
    monkeypatch: pytest.MonkeyPatch, foreign_key: bool, guarded: bool
) -> None:
    import json
    from unittest.mock import MagicMock

    identity = "a" * 64
    child = MagicMock(returncode=76)
    changed = "../outside" if foreign_key else identity
    child.communicate.return_value = (json.dumps([changed]).encode(), None)
    monkeypatch.setattr("final_cut.catalog_store.subprocess.Popen", lambda *a, **kw: child)
    request = Exchange(
        table="footage_quality",
        compare_samples=guarded,
        insert=[
            catalog_store.Row(
                key=identity,
                fields={"local_sample_hash": "b" * 64} if guarded else {"method": "measured"},
            )
        ],
        lookup=[identity],
    )
    if foreign_key:
        with pytest.raises(catalog_store.CatalogUnavailableError):
            catalog_store.exchange("paired", request)
    else:
        with pytest.raises(catalog_store.CatalogSamplesChangedError) as conflict:
            catalog_store.exchange("paired", request)
        assert conflict.value.keys == [identity]
