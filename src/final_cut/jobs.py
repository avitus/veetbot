"""Grant-scoped durable FIFO for the editing Mac. Only the socket owner starts a consumer."""

from __future__ import annotations

import contextlib
import json
import re
import sqlite3
import subprocess
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextvars import ContextVar
from functools import partial
from pathlib import Path
from typing import Any, NamedTuple

from final_cut import media
from final_cut.catalog import (
    ASSESSMENT_UPLOADS,
    SCENE_DRAFTS,
    AssessmentUploads,
    CatalogEdit,
    CatalogStoppedError,
    FootageCatalog,
    SceneDrafts,
)
from final_cut.catalog_store import (
    CatalogRejectedError,
    CatalogSamplesChangedError,
    CatalogUnavailableError,
    Row,
)
from final_cut.editor import (
    Editor,
    FolderSelectionPendingError,
    ReelSelectionPendingError,
    preview_verified,
)
from final_cut.progress import STEP_RECORDER, WORK_CHECKPOINT, quantity
from final_cut.protocol import REQUEST, Cut, Excerpt, HighlightReel, ReviewExcerpts, Revision
from final_cut.recovery import (
    ARTIFACT_LINKS,
    CONFIRMING_ASSESSMENTS,
    WAITING_FOR_FILES,
    ArtifactOwner,
    record_items,
    recover_jobs,
    remove_links,
)
from final_cut.reel import ReelStage

Work = ReviewExcerpts | Excerpt | Cut | Revision | HighlightReel
Result = dict[str, Any]
CATALOG_RETRY_SECONDS = 300
_PENDING_STEPS: ContextVar[tuple[str, dict[str, str]] | None] = ContextVar(
    "pending_edit_steps", default=None
)


class LiveProgress(NamedTuple):
    job: str
    stage: str
    done: int | None
    total: int | None


def pending_steps(job: str) -> dict[str, str] | None:
    bound = _PENDING_STEPS.get()
    return bound[1] if bound and bound[0] == job else None


def checkpoint_steps(job: str, result: Result) -> Result:
    pending = pending_steps(job)
    return {**result, "_pending_steps": dict(pending)} if pending else result


def check_capacity(db: sqlite3.Connection, *, catalog: bool) -> None:
    active, paired = db.execute(
        "SELECT count(*), count(catalog_host) FROM jobs WHERE status IN ('queued','running')"
    ).fetchone()
    if active >= 16 or (catalog and paired >= 15):
        raise ValueError("The editing queue is full. Try again after a job finishes.")


_HAS_PUBLICATION = (
    "json_type(CASE WHEN json_valid(result) THEN result ELSE '{}' END, "
    "'$._catalog_publication') IS 'object'"
)
_PRUNE_RECEIPTS = f"""DELETE FROM jobs WHERE rowid IN (
    SELECT rowid FROM jobs WHERE status IN ('complete','failed','gaps')
    AND NOT (grant_id IS ? AND status='gaps' AND {_HAS_PUBLICATION})
    ORDER BY finished_at DESC, rowid DESC LIMIT -1 OFFSET 256)"""


def init_reel_checkpoints(db: sqlite3.Connection) -> None:
    columns = {r["name"]: r["pk"] for r in db.execute("PRAGMA table_info(reel_checkpoints)")}
    migrate = bool(columns) and not columns.get("scope")
    if migrate:
        db.execute("ALTER TABLE reel_checkpoints RENAME TO previous_reel_checkpoints")
    db.execute("""CREATE TABLE IF NOT EXISTS reel_checkpoints (
        job TEXT NOT NULL REFERENCES jobs(job) ON DELETE CASCADE,
        phase TEXT NOT NULL, scope TEXT NOT NULL, done INTEGER NOT NULL,
        scene TEXT, PRIMARY KEY(job,phase,scope))""")
    if columns and not migrate and "scene" not in columns:
        db.execute("ALTER TABLE reel_checkpoints ADD COLUMN scene TEXT")
    if migrate:
        scope = "scope" if "scope" in columns else "''"
        db.execute(
            f"INSERT INTO reel_checkpoints(job,phase,scope,done) "
            f"SELECT job,phase,{scope},done FROM previous_reel_checkpoints"
        )
        db.execute("DROP TABLE previous_reel_checkpoints")


class EditJobs:
    def __init__(
        self,
        editor: Editor,
        execute: Callable[[Excerpt | Cut | Revision], Result],
        build_reel: Callable[[HighlightReel, str, ReelStage, threading.Event], Result | None]
        | None = None,
    ):
        self.build_reel = build_reel
        self.editor = editor
        self.execute = execute
        self.path: Path = editor.state / "jobs.sqlite3"
        self.wake = threading.Event()
        self.stopping = threading.Event()
        self._admission = threading.Lock()
        # One consumer publishes immutable snapshots for concurrent Activity readers.
        self._live_progress: LiveProgress | None = None
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS jobs (
                job TEXT UNIQUE NOT NULL, grant_id TEXT NOT NULL, request TEXT NOT NULL,
                status TEXT NOT NULL, stage TEXT NOT NULL, done INTEGER NOT NULL,
                total INTEGER NOT NULL, result TEXT NOT NULL)""")
            columns = {r["name"] for r in db.execute("PRAGMA table_info(jobs)")}
            if "finished_at" not in columns:
                db.execute("ALTER TABLE jobs ADD COLUMN finished_at REAL NOT NULL DEFAULT 0")
            if "catalog_retry_at" not in columns:
                db.execute("ALTER TABLE jobs ADD COLUMN catalog_retry_at REAL NOT NULL DEFAULT 0")
            if "catalog_host" not in columns:
                db.execute("ALTER TABLE jobs ADD COLUMN catalog_host TEXT")
            if "picker_unclaimed" not in columns:
                db.execute(
                    "ALTER TABLE jobs ADD COLUMN picker_unclaimed INTEGER NOT NULL DEFAULT 0"
                )
                db.execute("""UPDATE jobs SET picker_unclaimed=1 WHERE job=grant_id
                              AND json_valid(request)
                              AND json_extract(request,'$.operation')='highlight_reel'
                              AND status IN ('queued','running')""")
            db.execute("""CREATE TABLE IF NOT EXISTS reel_receipts (
                handle TEXT PRIMARY KEY,
                job TEXT NOT NULL REFERENCES jobs(job) ON DELETE CASCADE)""")
            db.execute("""CREATE TABLE IF NOT EXISTS completed_steps (
                job TEXT NOT NULL REFERENCES jobs(job) ON DELETE CASCADE,
                title TEXT NOT NULL, detail TEXT NOT NULL, PRIMARY KEY(job,title))""")
            db.execute("""CREATE TABLE IF NOT EXISTS pending_reel_previews (
                job TEXT PRIMARY KEY REFERENCES jobs(job) ON DELETE CASCADE,
                outcome TEXT NOT NULL)""")
            db.execute("""DELETE FROM pending_reel_previews WHERE job NOT IN
                (SELECT job FROM jobs WHERE status IN ('queued','running'))""")
            init_reel_checkpoints(db)
            db.execute("""CREATE TABLE IF NOT EXISTS interruptions (
                job TEXT PRIMARY KEY, checkpoint INTEGER NOT NULL, count INTEGER NOT NULL)""")
            db.execute("""DELETE FROM interruptions WHERE job NOT IN (
                SELECT job FROM jobs WHERE status IN ('queued','running'))""")
            db.execute("""CREATE TABLE IF NOT EXISTS pending_assessment_uploads (
                job TEXT PRIMARY KEY REFERENCES jobs(job) ON DELETE CASCADE,
                label TEXT NOT NULL, payload TEXT NOT NULL,
                replay_interruptions INTEGER NOT NULL DEFAULT 0)""")
            if "replay_interruptions" not in {
                r["name"] for r in db.execute("PRAGMA table_info(pending_assessment_uploads)")
            }:
                db.execute(
                    "ALTER TABLE pending_assessment_uploads "
                    "ADD COLUMN replay_interruptions INTEGER NOT NULL DEFAULT 0"
                )
            db.execute("""DELETE FROM pending_assessment_uploads WHERE job NOT IN
                      (SELECT job FROM jobs WHERE status IN ('queued','running'))""")
            published_links = recover_jobs(db, editor.state)
            db.execute("""DELETE FROM reel_checkpoints WHERE job IN
                (SELECT job FROM jobs WHERE status IN ('complete','gaps','failed'))""")
            db.execute(_PRUNE_RECEIPTS, (self.editor.recorded_grant(),))
        remove_links(published_links)
        self.thread = threading.Thread(target=self.consume, daemon=True, name="edit-jobs")

    @contextlib.contextmanager
    def db(self, *, timeout: float = 5.0) -> Iterator[sqlite3.Connection]:
        with contextlib.closing(sqlite3.connect(self.path, timeout=timeout)) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            db.row_factory = sqlite3.Row
            yield db

    def submit(self, request: Work) -> Result:
        with self.submission(request) as receipt:
            return receipt

    @contextlib.contextmanager
    def submission(
        self,
        request: Work,
        *,
        select_folder: Callable[[], str] | None = None,
        cancel_folder: Callable[[str], None] | None = None,
    ) -> Iterator[Result]:
        """Keep shutdown behind an admitted submission until its receipt is sent."""
        with self._admission:
            if self.stopping.is_set():
                raise ValueError("The editing worker is stopping. Retry after it restarts.")
            ticket = None
            if isinstance(request, HighlightReel) and request.grant is None and select_folder:
                # A full or stopping queue cannot open a panel and suspend the current grant.
                with self.db() as db:
                    if (
                        request.receipt_id
                        and db.execute(
                            "SELECT 1 FROM jobs WHERE grant_id=?", (request.receipt_id,)
                        ).fetchone()
                    ):
                        raise ValueError("This reel has a receipt. Use job_status to recover it.")
                    check_capacity(db, catalog=self.editor.catalog_host is not None)
                # Wake a sleeping consumer even if admission stops before a job row exists.
                self.wake.set()
                ticket = select_folder()
                request = request.model_copy(update={"grant": ticket})
            try:
                job = self._enqueue(request, picking=ticket is not None)
            except Exception:
                if ticket is not None and cancel_folder is not None:
                    cancel_folder(ticket)
                raise
            assert request.grant is not None
            yield self.receipt(request, request.grant, job)

    def _enqueue(self, request: Work, *, picking: bool) -> str:
        exclude = {"receipt_id"}
        if isinstance(request, HighlightReel) and not request.catalog_only:
            exclude.add("catalog_only")
        raw = request.model_dump_json(exclude=exclude)
        handle = request.receipt_id if isinstance(request, HighlightReel) else None
        if request.grant is None:
            raise ValueError("An editing job requires a specific folder grant.")
        lock = self.editor.receipt_lock if picking else self.editor.grant_lock
        with lock(request.grant), self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            if handle:
                previous = db.execute(
                    "SELECT jobs.job,request,grant_id FROM reel_receipts "
                    "JOIN jobs USING(job) WHERE handle=?",
                    (handle,),
                ).fetchone()
                if previous:
                    if previous["request"] != raw or previous["grant_id"] != request.grant:
                        raise ValueError("This receipt belongs to a different reel.")
                    return str(previous["job"])
            host = self.editor.catalog_host if isinstance(request, HighlightReel) else None
            row = db.execute(
                "SELECT job FROM jobs WHERE request=? AND catalog_host IS ? "
                "AND status IN ('queued','running')",
                (raw, host),
            ).fetchone()
            if row:
                job = str(row["job"])
            else:
                check_capacity(db, catalog=host is not None)
                if host and isinstance(request, HighlightReel) and not request.catalog_only:
                    # Reserve repair storage at admission. A parked edit cannot evict another.
                    reserved = db.execute(
                        "SELECT count(*) FROM jobs WHERE grant_id=? AND catalog_host IS NOT NULL "
                        "AND ((status IN ('queued','running') AND "
                        "coalesce(json_extract(request,'$.catalog_only'),0)=0) OR "
                        f"(status='gaps' AND {_HAS_PUBLICATION}))",
                        (request.grant,),
                    ).fetchone()[0]
                    if reserved >= 256:
                        raise ValueError(
                            "Repair pending catalog publications before starting another reel."
                        )
                job = request.grant if picking else (handle or uuid.uuid4().hex)
                total = len(request.shots) if isinstance(request, ReviewExcerpts) else 1
                db.execute(
                    "INSERT INTO jobs (job,grant_id,request,status,stage,done,total,result,"
                    "picker_unclaimed,catalog_host) "
                    "VALUES (?,?,?,'queued','Queued on Mac',0,?,'{}',?,?)",
                    (job, request.grant, raw, total, int(picking), host),
                )
            if handle:
                db.execute("INSERT INTO reel_receipts(handle,job) VALUES (?,?)", (handle, job))
        self.wake.set()
        return job

    def receipt(self, request: Work, grant: str, job: str) -> Result:
        next_step = (
            "Link progress_url in chat. The Mac will continue to a verified preview."
            if isinstance(request, HighlightReel)
            else "Reply with the exact progress_url link in this chat and end the turn. "
            "The Mac chat displays live progress. On a follow-up, read job_status for the result."
        )
        if isinstance(request, HighlightReel) and request.catalog_only:
            next_step = "Link progress_url in chat. The Mac will finish cataloging the folder."
        return {
            **self.status(grant, job, public=True),
            "grant": request.grant,
            "job": job,
            "progress_url": f"http://127.0.0.1:{self.editor.port}/{request.grant}/{job}/progress.json",
            "next_step": next_step,
        }

    def status(self, grant: str, job: str, *, public: bool = False) -> Result:
        with self.editor.receipt_lock(grant), self.db() as db:
            db.execute("BEGIN")
            row = db.execute(
                "SELECT * FROM jobs WHERE job=coalesce("
                "(SELECT job FROM reel_receipts WHERE handle=?),?) AND grant_id=?",
                (job, job, grant),
            ).fetchone()
            if row is None:
                raise ValueError("Unknown editing job for this folder.")
            result = json.loads(row["result"])
            publishing = result.pop("_catalog_publication", None) is not None
            view = {key: row[key] for key in ("status", "stage", "done", "total")}
            steps = dict(
                db.execute(
                    "SELECT title, detail FROM completed_steps WHERE job=? ORDER BY rowid",
                    (row["job"],),
                )
            )
            steps.update(result.pop("_pending_steps", {}))
            live = self._live_progress
            if live and live.job == row["job"] and row["status"] == "running":
                view["stage"] = live.stage
                if live.done is not None:
                    view["done"] = live.done
                if live.total is not None:
                    view["total"] = live.total
            # The acknowledged catalog key and clip counts are already durable in the result.
            if (
                row["status"] == "complete"
                and result.get("catalog_edit")
                and "selected_shots" in result
            ):
                steps["Published edit"] = quantity(result["selected_shots"], "shot")
            if steps:
                view["completed_steps"] = [
                    {"title": title, "detail": detail} for title, detail in steps.items()
                ]
            if publishing or row["status"] == "complete":
                if "selected_shots" in result and "selected_clips" in result:
                    counts = (
                        f"{quantity(result['selected_shots'], 'shot')} from "
                        f"{quantity(result['selected_clips'], 'clip')}"
                    )
                    if " · " not in view["stage"]:
                        view["stage"] += f" · {counts}"
                elif isinstance(result.get("catalog"), dict) and "clips" in result["catalog"]:
                    view["stage"] += f" · {quantity(result['catalog']['clips'], 'clip')} cataloged"
            view["gap_count"] = len(result.get("gaps", []))
            if public:
                if "preview" in result and (
                    row["status"] == "complete"
                    or (publishing and row["status"] in {"queued", "running", "gaps"})
                ):
                    view["version"] = result["version"]
                return view
            return {**view, "job": job, "result": result}

    def unclaimed_choice(self, ticket: str) -> bool:
        with self.db() as db:
            return (
                db.execute(
                    """SELECT 1 FROM jobs WHERE grant_id=? AND picker_unclaimed=1
                                 AND status IN ('queued','running') LIMIT 1""",
                    (ticket,),
                ).fetchone()
                is not None
            )

    def claim_choice(self, job: str, ticket: str) -> None:
        with self.db() as db:
            db.execute(
                "UPDATE jobs SET picker_unclaimed=0 WHERE job=? AND grant_id=? "
                "AND picker_unclaimed=1",
                (job, ticket),
            )

    def fail_choice(self, ticket: str, reason: str) -> None:
        with self.db() as db:
            row = db.execute(
                """SELECT job FROM jobs WHERE grant_id=? AND picker_unclaimed=1
                                AND status IN ('queued','running')""",
                (ticket,),
            ).fetchone()
        if row is not None:
            self.update(row["job"], "failed", reason, result={"stage": reason})
            self.wake.set()

    def recover_selection(self) -> None:
        # Hold the grant fence through the database commit and release of the pending ticket.
        interrupted = "Folder selection was interrupted. Start a new reel to choose a folder."
        with self.editor.grant_lock():
            # A canceled picker can also have closed before its running job published the result.
            with self.db() as db:
                db.executemany(
                    "UPDATE jobs SET status='failed', stage=?, finished_at=? WHERE grant_id=? "
                    "AND status IN ('queued','running')",
                    [(interrupted, time.time(), t) for t in self.editor.ended_tickets()],
                )
                db.execute(_PRUNE_RECEIPTS, (self.editor.recorded_grant(),))
            ticket, is_reel = self.editor.pending_selection()
            if ticket is None:
                return
            if self.editor.recorded_grant() == ticket:
                with contextlib.suppress(OSError):
                    self.editor.release_selection(ticket, receipt=False)
                return
            with self.db() as db:
                rows = db.execute(
                    "SELECT job,request FROM jobs WHERE grant_id=?", (ticket,)
                ).fetchall()
            for row in rows:
                if isinstance(REQUEST.validate_json(row["request"]), HighlightReel):
                    self.update(row["job"], "failed", interrupted)
                    self.editor.release_selection(ticket, receipt=True)
                    return
            if is_reel:
                self.editor.release_selection(ticket, receipt=False)

    def picker_to_service(self) -> str | None:
        # Admission owns this lock through commit. A missing row after that point is an orphan.
        with self._admission, self.editor.grant_lock():
            ticket, reel = self.editor.pending_selection()
            if not reel or ticket is None:
                return None
            if self.editor.recorded_grant() == ticket:
                # Post-commit housekeeping may have failed; the new grant is already authoritative.
                with contextlib.suppress(OSError):
                    self.editor.release_selection(ticket, receipt=False)
                return None
            with self.db() as db:
                row = db.execute(
                    "SELECT status FROM jobs WHERE grant_id=? AND job=?", (ticket, ticket)
                ).fetchone()
            if row is not None and row["status"] in {"queued", "running"}:
                return ticket
            self.editor.release_selection(ticket, receipt=row is not None)
            return None

    def consume(self) -> None:
        delay = 0.1
        while not self.stopping.is_set():
            self.wake.clear()
            try:
                ticket = self.picker_to_service()
                with self.db() as db:
                    now = time.time()
                    row = db.execute(
                        "SELECT * FROM jobs WHERE status IN ('queued','running') "
                        "AND catalog_retry_at<=? "
                        "ORDER BY CASE WHEN grant_id=? THEN 0 ELSE 1 END, rowid LIMIT 1",
                        (now, ticket),
                    ).fetchone()
                    next_retry = (
                        None
                        if row
                        else db.execute(
                            "SELECT min(catalog_retry_at) FROM jobs "
                            "WHERE status IN ('queued','running')"
                        ).fetchone()[0]
                    )
                if row is None:
                    if not self.stopping.is_set():
                        self.wake.wait(max(0.0, next_retry - now) if next_retry else None)
                else:
                    self.process(row)
                delay = 0.1
            except (sqlite3.Error, OSError):
                # Retry durable picker release and queue reads after storage recovers.
                self.stopping.wait(delay)
                delay = min(5.0, 2 * delay)

    def process(self, row: sqlite3.Row) -> None:
        job = row["job"]
        pending: dict[str, str] = {}
        token = _PENDING_STEPS.set((job, pending))
        try:
            result = json.loads(row["result"])
            pending.update(result.get("_pending_steps", {}))
            request = REQUEST.validate_json(row["request"])
            if not isinstance(request, (ReviewExcerpts, Excerpt, Cut, Revision, HighlightReel)):
                raise ValueError("Invalid stored editing job.")
            if (
                isinstance(request, HighlightReel)
                and request.grant is not None
                and self.publish_saved_outcome(
                    job, request.grant, catalog_only=request.catalog_only
                )
            ):
                return
            if (
                isinstance(request, HighlightReel)
                and row["catalog_host"] != self.editor.catalog_host
            ):
                if "_catalog_publication" in json.loads(row["result"]):
                    self.update(
                        job,
                        "gaps",
                        "Preview ready. Restore the original pairing and retry publication.",
                    )
                    return
                self.update(
                    job,
                    "failed",
                    "Catalog pairing changed. Start a job on the paired Mac.",
                    result={},
                )
                return
            if row["stage"] == WAITING_FOR_FILES:
                with self.db() as db:
                    db.execute("BEGIN IMMEDIATE")
                    links = recover_jobs(db, self.editor.state, job)
                remove_links(links)
                return
            if isinstance(request, HighlightReel) and request.grant and self.editor.catalog_host:
                self.retry_assessment_upload(job, request.grant, self.editor.catalog_host)
            self.run(job, request, row["done"], result)
        except CatalogSamplesChangedError as exc:
            # Discard only obsolete drafts before forgetting the replay batch. A crash
            # before the transaction commits repeats the comparison on the next attempt.
            for identity in exc.keys:
                (self.editor.state / row["grant_id"] / "catalog-pending" / identity).unlink(
                    missing_ok=True
                )
            with self.db() as db:
                db.execute("DELETE FROM pending_assessment_uploads WHERE job=?", (job,))
                db.execute(
                    "UPDATE jobs SET status='queued',stage='Rechecking corrected samples' "
                    "WHERE job=? AND status='running'",
                    (job,),
                )
        except CatalogStoppedError:
            self.update(job, "queued", "Resuming on Mac")
        except ReelSelectionPendingError:
            self.update(job, "queued", "Waiting for folder selection")
            # The picker row normally commits before this read. Avoid spinning during admission.
            self.stopping.wait(0.05)
        except FolderSelectionPendingError:
            # The completed outcome can wait for an ordinary manual choice without holding the FIFO.
            with self.db() as db:
                deferred = db.execute(
                    """UPDATE jobs SET status='queued', stage='Waiting for folder selection',
                    catalog_retry_at=?, result=json_patch(result,?),
                    done=coalesce(?,done), total=coalesce(?,total) WHERE job=?
                    AND status IN ('running','queued') AND job IN
                    (SELECT job FROM pending_reel_previews)""",
                    (
                        time.time() + 1,
                        json.dumps(checkpoint_steps(job, {})),
                        *self.live_counts(job),
                        job,
                    ),
                ).rowcount
            if not deferred:
                self.update(
                    job, "failed", "Folder selection interrupted the job. Check the folder."
                )
        except (CatalogRejectedError, CatalogUnavailableError) as exc:
            with self.db() as db:
                saved = json.loads(
                    db.execute("SELECT result FROM jobs WHERE job=?", (job,)).fetchone()[0]
                )
                publishing = "_catalog_publication" in saved
                if isinstance(exc, CatalogUnavailableError):
                    stage = (
                        "Preview ready. Retrying the footage catalog after a receiver failure."
                        if publishing
                        else "Waiting for the footage catalog. Check the Mac pairing."
                    )
                    db.execute(
                        "UPDATE jobs SET status='queued', stage=?, catalog_retry_at=?, "
                        "result=?,done=coalesce(?,done),total=coalesce(?,total) "
                        "WHERE job=? AND status IN ('queued','running')",
                        (
                            stage,
                            time.time() + CATALOG_RETRY_SECONDS,
                            json.dumps(checkpoint_steps(job, saved)),
                            *self.live_counts(job),
                            job,
                        ),
                    )
                    return
            if publishing:
                self.update(
                    job,
                    "gaps",
                    "Preview ready. Repair the catalog receiver and retry publication on the Mac.",
                )
                return
            self.update(
                job,
                "failed",
                "Check the footage catalog receiver and its database limits.",
                result={},
            )
        except sqlite3.Error:
            raise
        except Exception:
            # Exception text can contain private source paths or notes.
            self.update(
                job,
                "failed",
                "Check the selected folder, local editor and free disk space. Submit again.",
            )
        finally:
            self._live_progress = None
            _PENDING_STEPS.reset(token)

    def live_counts(self, job: str) -> tuple[int | None, int | None]:
        live = self._live_progress
        return (live.done, live.total) if live and live.job == job else (None, None)

    def update(
        self,
        job: str,
        status: str,
        stage: str,
        *,
        done: int | None = None,
        total: int | None = None,
        result: Result | None = None,
    ) -> bool:
        live = self._live_progress
        if live and live.job == job:
            done = live.done if done is None else done
            total = live.total if total is None else total
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            if status == "failed":
                # A folder picker can interrupt either dispatch or acknowledgment after rendering.
                retained = db.execute(
                    f"SELECT 1 FROM jobs WHERE job=? AND {_HAS_PUBLICATION}", (job,)
                ).fetchone()
                if retained:
                    status = "gaps"
                    stage = "Preview ready. Check the folder and pairing, then retry publication."
                    result = None
            if pending_steps(job):
                if result is None:
                    stored = db.execute("SELECT result FROM jobs WHERE job=?", (job,)).fetchone()
                    if stored is None:
                        return False
                    result = json.loads(stored["result"])
                assert result is not None
                result = checkpoint_steps(job, result)
            changed = db.execute(
                """UPDATE jobs SET status=?, stage=?, done=coalesce(?,done),
                       total=coalesce(?,total), result=coalesce(?,result),
                       finished_at=coalesce(?,finished_at)
                       WHERE job=? AND status IN ('queued','running')""",
                (
                    status,
                    stage,
                    done,
                    total,
                    json.dumps(result) if result is not None else None,
                    time.time() if status in {"complete", "gaps", "failed"} else None,
                    job,
                ),
            )
            if status in {"complete", "gaps", "failed"}:
                db.execute("DELETE FROM pending_reel_previews WHERE job=?", (job,))
                db.execute("DELETE FROM reel_checkpoints WHERE job=?", (job,))
                db.execute("DELETE FROM pending_assessment_uploads WHERE job=?", (job,))
                db.execute("DELETE FROM interruptions WHERE job=?", (job,))
                db.execute(_PRUNE_RECEIPTS, (self.editor.recorded_grant(),))
            if changed.rowcount and live and live.job == job:
                self._live_progress = None
            return changed.rowcount > 0

    def retain_catalog_edit(self, job: str, grant: str, outcome: Result, edit: CatalogEdit) -> None:
        with self.editor.grant_lock(grant):
            self.update(
                job,
                "running",
                "Saving the verified edit",
                result={**outcome, "_catalog_publication": edit.model_dump()},
            )

    def retry_publication(self, grant: str, handle: str) -> Result:
        """Readmit a retained, previously refused edit after an operator repairs the receiver."""
        with self._admission, self.editor.grant_lock(grant), self.db() as db:
            if self.stopping.is_set():
                raise ValueError("The editing worker is stopping. Retry after it restarts.")
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT job, catalog_host, status, result FROM jobs WHERE grant_id=? AND job="
                "coalesce((SELECT job FROM reel_receipts WHERE handle=?), ?)",
                (grant, handle, handle),
            ).fetchone()
            if (
                not row
                or not row["catalog_host"]
                or row["catalog_host"] != self.editor.catalog_host
            ):
                raise ValueError("This receipt does not belong to the active catalog pairing.")
            outcome = json.loads(row["result"])
            status = row["status"]
            if status == "complete" and outcome.get("catalog_edit"):
                return {"status": "complete"}
            if not outcome.get("_catalog_publication") or status not in {
                "gaps",
                "queued",
                "running",
            }:
                raise ValueError("This job has no verified edit awaiting catalog publication.")
            if status == "gaps":
                check_capacity(db, catalog=True)
                db.execute(
                    "UPDATE jobs SET status='queued',stage='Retrying verified edit publication',"
                    "catalog_retry_at=0 WHERE job=?",
                    (row["job"],),
                )
                status = "queued"
        self.wake.set()
        return {"status": status}

    def pending_catalog_edit(self, job: str) -> tuple[Result, CatalogEdit] | None:
        with self.db() as db:
            outcome = json.loads(
                db.execute("SELECT result FROM jobs WHERE job=?", (job,)).fetchone()[0]
            )
        publication = outcome.pop("_catalog_publication", None)
        if publication is None:
            return None
        return outcome, CatalogEdit.model_validate(publication)

    def publish_saved_outcome(self, job: str, grant: str, *, catalog_only: bool) -> bool:
        with self.db() as db:
            row = db.execute(
                "SELECT outcome FROM pending_reel_previews WHERE job=?", (job,)
            ).fetchone()
        if row is None:
            return False
        self.editor.active(grant)
        outcome = json.loads(row["outcome"])
        version = outcome.get("version")
        if catalog_only and isinstance(outcome.get("catalog"), dict):
            ready_stage = "Catalog ready"
        elif (
            not catalog_only
            and isinstance(version, str)
            and re.fullmatch("[a-f0-9]{32}", version)
            and preview_verified(self.editor.state / grant / version)
        ):
            ready_stage = "Preview ready"
        else:
            with self.db() as db:
                db.execute("DELETE FROM pending_reel_previews WHERE job=?", (job,))
            return False
        with self.editor.grant_lock(grant):
            self.update(job, "complete", ready_stage, result=outcome)
        return True

    def prepare_assessment_upload(self, job: str, label: str, rows: list[Row]) -> None:
        with self.db() as db:
            db.execute(
                "INSERT INTO pending_assessment_uploads(job,label,payload) VALUES (?,?,?)",
                (job, label, json.dumps([row.model_dump() for row in rows])),
            )

    def acknowledge_assessment_upload(self, job: str, label: str, rows: list[Row]) -> None:
        with self.db() as db:
            record_items(db, job, [(label, row.key) for row in rows])
            db.execute("DELETE FROM pending_assessment_uploads WHERE job=?", (job,))

    def retry_assessment_upload(self, job: str, grant: str, host: str) -> None:
        with self.db() as db:
            pending = db.execute(
                "SELECT label,payload FROM pending_assessment_uploads WHERE job=?", (job,)
            ).fetchone()
        if pending is None:
            return
        rows = [Row.model_validate(row) for row in json.loads(pending["payload"])]
        if not self.update(job, "running", CONFIRMING_ASSESSMENTS, done=0, total=len(rows)):
            return
        self.editor.active(grant)
        catalog = FootageCatalog(self.editor, grant, host, self.stopping, lambda *_: None)
        confirmed, _ = catalog.save_assessments(rows)
        self.acknowledge_assessment_upload(job, pending["label"], confirmed)

    def load_scene(self, job: str, identity: str) -> Row | None:
        with self.db() as db:
            draft = db.execute(
                "SELECT scene FROM reel_checkpoints WHERE job=? AND phase='scenes' AND scope=?",
                (job, identity),
            ).fetchone()
        return Row.model_validate_json(draft["scene"]) if draft and draft["scene"] else None

    def save_scene(self, job: str, row: Row) -> None:
        # Stage the exact upload and its recovery credit together, before contacting the server.
        with self.db() as db:
            saved = db.execute(
                """INSERT INTO reel_checkpoints(job,phase,scope,done,scene)
                VALUES (?,'scenes',?,1,?) ON CONFLICT(job,phase,scope) DO UPDATE SET
                scene=excluded.scene WHERE reel_checkpoints.scene IS NULL""",
                (job, row.key, row.model_dump_json()),
            )
            if saved.rowcount:
                db.execute("DELETE FROM interruptions WHERE job=?", (job,))

    def run(self, job: str, request: Work, done: int, result: Result) -> None:
        last_done: int | None = None
        last_total: int | None = None

        def stage(text: str, done: int | None = None, total: int | None = None) -> None:
            nonlocal last_done, last_total
            if done is not None:
                last_done = done
            if total is not None:
                last_total = total
            self._live_progress = LiveProgress(job, text, last_done, last_total)

        if isinstance(request, HighlightReel):
            if self.build_reel is None or request.grant is None:
                raise ValueError("Cannot run the stored highlight reel.")
            if not self.update(job, "running", "Starting reel", done=0, total=0):
                return

            recorded: dict[str, str] = {}

            inherited = pending_steps(job)
            pending: dict[str, str] = {} if inherited is None else inherited
            pending.update(result.get("_pending_steps", {}))

            def flush_steps() -> None:
                if not pending and last_done is None and last_total is None:
                    return
                with contextlib.suppress(sqlite3.Error):
                    with self.db(timeout=0) as db:
                        db.executemany(
                            """INSERT INTO completed_steps(job,title,detail)
                            SELECT job,?,? FROM jobs WHERE job=? AND status='running'
                            ON CONFLICT(job,title) DO UPDATE SET detail=excluded.detail
                            WHERE detail != excluded.detail""",
                            [(t, d, job) for t, d in pending.items()],
                        )
                        db.execute(
                            """UPDATE jobs SET result=json_remove(result, '$._pending_steps'),
                            done=coalesce(?,done), total=coalesce(?,total)
                            WHERE job=? AND status='running'""",
                            (last_done, last_total, job),
                        )
                    recorded.update(pending)
                    pending.clear()

            def record_step(title: str, detail: str) -> None:
                if recorded.get(title) == detail and not pending:
                    return
                pending[title] = detail
                if not media.in_reply_budget():
                    flush_steps()

            with self.db() as db:
                seen = {
                    (row["phase"], row["scope"])
                    for row in db.execute(
                        "SELECT phase,scope FROM reel_checkpoints WHERE job=?", (job,)
                    )
                }

            def checkpoint(phase: str, items: tuple[str, ...]) -> None:
                fresh = {(phase, item) for item in items if (phase, item) not in seen}
                if fresh:
                    with self.db() as db:
                        record_items(db, job, fresh)
                    seen.update(fresh)
                if phase in {"original_digest", "excerpts", "focus", "stability"}:
                    remove_links([owner.marker(phase, item) for item in items])

            owner = ArtifactOwner(self.editor.state / request.grant, job)
            links_token = ARTIFACT_LINKS.set(owner)
            upload_token = ASSESSMENT_UPLOADS.set(
                AssessmentUploads(
                    partial(self.prepare_assessment_upload, job),
                    partial(self.acknowledge_assessment_upload, job),
                )
            )
            scene_token = SCENE_DRAFTS.set(
                SceneDrafts(partial(self.load_scene, job), partial(self.save_scene, job))
            )
            checkpoint_token = WORK_CHECKPOINT.set(checkpoint)
            token = media.JOB_STAGE.set(stage)
            recorder = STEP_RECORDER.set(record_step)
            pending_token = _PENDING_STEPS.set((job, pending))
            try:
                outcome = self.build_reel(request, job, stage, self.stopping)
                if outcome is not None:
                    outcome = checkpoint_steps(job, outcome)
                if outcome is None:
                    self.update(job, "queued", "Resuming on Mac")
                elif "preview" in outcome or (request.catalog_only and "catalog" in outcome):
                    ready_stage = "Catalog ready" if request.catalog_only else "Preview ready"
                    try:
                        with self.editor.grant_lock(request.grant):
                            self.update(job, "complete", ready_stage, result=outcome)
                    except FolderSelectionPendingError:
                        # Keep the result private until its grant can publish a completion receipt.
                        with self.db() as db:
                            db.execute(
                                """INSERT OR REPLACE INTO pending_reel_previews
                                SELECT job,? FROM jobs WHERE job=?
                                AND status IN ('queued','running')""",
                                (json.dumps(outcome), job),
                            )
                        raise
                else:
                    self.update(job, "failed", outcome["stage"], result=outcome)
            finally:
                flush_steps()
                _PENDING_STEPS.reset(pending_token)
                WORK_CHECKPOINT.reset(checkpoint_token)
                SCENE_DRAFTS.reset(scene_token)
                ASSESSMENT_UPLOADS.reset(upload_token)
                ARTIFACT_LINKS.reset(links_token)
                STEP_RECORDER.reset(recorder)
                media.JOB_STAGE.reset(token)
            return

        review = isinstance(request, (ReviewExcerpts, Excerpt))
        self.editor.active(request.grant)
        self.update(job, "running", "Reviewing excerpts" if review else "Rendering preview")
        token = media.JOB_STAGE.set(stage)
        try:
            if isinstance(request, ReviewExcerpts):
                evidence = result.setdefault("evidence", [])
                gaps = result.setdefault("gaps", [])
                for index in range(done, len(request.shots)):
                    if self.stopping.is_set():
                        self.update(job, "queued", "Resuming on Mac")
                        return
                    self.editor.active(request.grant)
                    shot = request.shots[index]
                    try:
                        item = self.execute(
                            Excerpt(operation="excerpt", grant=request.grant, shot=shot)
                        )
                    except ReelSelectionPendingError:
                        raise
                    except (ValueError, OSError, subprocess.SubprocessError):
                        self.editor.active(request.grant)
                        item = {}
                    if "evidence_id" in item:
                        evidence.append(item["evidence_id"])
                    else:
                        gaps.append({"clip": shot.clip, "first": shot.first, "end": shot.end})
                    done = index + 1
                    self.update(job, "running", "Reviewing excerpts", done=done, result=result)
            else:
                with media.reply_budget(
                    media.EXCERPT_TIMEOUT if review else media.PREVIEW_TIMEOUT,
                    seconds=270 if review else 3600,
                ):
                    result = self.execute(request)
                if result.get("status") in {"coverage_required", "excerpt_gap"}:
                    self.update(
                        job, "failed", "Check job status for the unfinished ranges.", result=result
                    )
                    return
                done = 1
            self.editor.active(request.grant)
            if result.get("gaps"):
                self.update(job, "gaps", "Review finished with gaps", done=done, result=result)
            else:
                self.update(
                    job,
                    "complete",
                    "Review complete" if review else "Preview ready",
                    done=done,
                    result=result,
                )
        finally:
            self._live_progress = None
            media.JOB_STAGE.reset(token)

    def close(self) -> None:
        with self._admission:
            self.stopping.set()
            self.wake.set()
        if self.thread.ident is not None:
            self.thread.join()
