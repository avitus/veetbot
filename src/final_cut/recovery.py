"""Attribute an atomic local publication to its reel across a worker exit."""

import contextlib
import os
import sqlite3
import time
from collections.abc import Collection
from contextvars import ContextVar
from pathlib import Path
from typing import NamedTuple

_DIRECTORY = {
    "original_digest": "source-digests",
    "excerpts": "",
    "focus": "catalog-pending",
    "stability": "catalog-pending",
}


class ArtifactOwner(NamedTuple):
    project: Path
    job: str

    def marker(self, phase: str, item: str) -> Path:
        return self.project / _DIRECTORY[phase] / f".reel-work.{self.job}.{phase}.{item}"


ARTIFACT_LINKS: ContextVar[ArtifactOwner | None] = ContextVar("reel_artifact_links", default=None)


def link_before_publication(phase: str, item: str, prepared: Path) -> None:
    owner = ARTIFACT_LINKS.get()
    if owner is None:
        return
    # The atomic publisher has already prepared this destination directory.
    link = owner.marker(phase, item)
    link.unlink(missing_ok=True)
    link.hardlink_to(prepared)


def record_items(db: sqlite3.Connection, job: str, items: Collection[tuple[str, str]]) -> None:
    advanced = db.executemany(
        """INSERT INTO reel_checkpoints(job,phase,scope,done) VALUES (?,?,?,1)
        ON CONFLICT(job,phase,scope) DO NOTHING""",
        [(job, phase, item) for phase, item in items],
    )
    if advanced.rowcount:
        db.execute("DELETE FROM interruptions WHERE job=?", (job,))


def remove_links(links: Collection[Path]) -> None:
    for link in links:
        # The receipt already committed. A later startup can safely retry cleanup.
        with contextlib.suppress(OSError):
            link.unlink(missing_ok=True)


def _marker_paths(
    directory: Path, prefix: str, owners: Collection[str], waiting: set[str]
) -> list[Path]:
    try:
        # pathlib glob hides permission failures, which must defer a terminal decision.
        with os.scandir(directory) as entries:
            return [directory / entry.name for entry in entries if entry.name.startswith(prefix)]
    except (FileNotFoundError, NotADirectoryError):
        return []
    except OSError:
        waiting.update(owners)
        return []


def reconcile_publications(
    db: sqlite3.Connection, state: Path, only_job: str | None = None
) -> tuple[list[Path], set[str]]:
    """Compare inodes before counting interruptions. Delete links only after the commit."""
    jobs = {
        row["job"]: (state / row["grant_id"], row["status"])
        for row in db.execute(
            "SELECT job,grant_id,status FROM jobs WHERE ? IS NULL OR job=?", (only_job, only_job)
        )
    }
    markers = []
    waiting: set[str] = set()
    # Read outstanding links from workers that used a dedicated recovery directory.
    for legacy_job_dir in _marker_paths(state / "reel-recovery", "", jobs.keys(), waiting):
        job = legacy_job_dir.name
        if only_job is not None and only_job != job:
            continue
        for link in _marker_paths(legacy_job_dir, "", [job], waiting):
            phase, _, item = link.name.partition(".")
            markers.append((link, job, phase, item))

    projects: dict[Path, set[str]] = {}
    for job, (project, _) in jobs.items():
        projects.setdefault(project, set()).add(job)
    for project, owners in projects.items():
        for directory in set(_DIRECTORY.values()):
            for link in _marker_paths(project / directory, ".reel-work.", owners, waiting):
                parts = link.name.split(".")
                if len(parts) == 5:
                    _, _, job, phase, item = parts
                    if phase in _DIRECTORY and link == ArtifactOwner(project, job).marker(
                        phase, item
                    ):
                        markers.append((link, job, phase, item))

    if only_job is not None:
        markers = [marker for marker in markers if marker[1] == only_job]
    deferred = set()
    for link, job, phase, item in markers:
        if job not in jobs or phase not in _DIRECTORY:
            continue
        project, status = jobs[job]
        if status not in ("running", "queued"):
            continue
        destination = project / _DIRECTORY[phase] / item
        if phase == "excerpts":
            destination /= "range.json"
        try:
            published = link.samefile(destination)
        except FileNotFoundError:
            continue
        except OSError:
            deferred.add(link)
            waiting.add(job)
            continue
        if published:
            record_items(db, job, [(phase, item)])
    return [link for link, _, _, _ in markers if link not in deferred], waiting


CONFIRMING_ASSESSMENTS = "Confirming saved assessments with the footage catalog"
WAITING_FOR_FILES = "Waiting to verify saved files on the Mac"


def recover_jobs(db: sqlite3.Connection, state: Path, only_job: str | None = None) -> list[Path]:
    links, waiting = reconcile_publications(db, state, only_job)
    rows = db.execute(
        """SELECT job, stage, done,
           json_extract(CASE WHEN json_valid(request) THEN request ELSE '{}' END,
                  '$.operation') AS operation,
           job IN (SELECT job FROM pending_reel_previews) OR
             json_type(CASE WHEN json_valid(result) THEN result ELSE '{}' END,
                       '$._catalog_publication') IS 'object' AS retained,
           job IN (SELECT job FROM pending_assessment_uploads) AS uploading FROM jobs
           WHERE (status='running' OR (status='queued' AND stage=?))
           AND (? IS NULL OR job=?)""",
        (WAITING_FOR_FILES, only_job, only_job),
    ).fetchall()
    for row in rows:
        job = row["job"]
        retry_at = 0.0
        if row["retained"]:
            stage = "Resuming the saved result"
        elif (
            job in waiting
            and row["operation"] == "highlight_reel"
            and row["stage"] != CONFIRMING_ASSESSMENTS
        ):
            # Revisit this interruption after storage is readable. Other jobs keep their turn.
            stage = WAITING_FOR_FILES
            retry_at = time.time() + 30
        elif row["uploading"]:
            if row["stage"] == CONFIRMING_ASSESSMENTS:
                count = db.execute(
                    """UPDATE pending_assessment_uploads
                    SET replay_interruptions=replay_interruptions+1
                    WHERE job=? RETURNING replay_interruptions""",
                    (job,),
                ).fetchone()[0]
                if count >= 3:
                    db.execute(
                        """UPDATE jobs SET status='failed', finished_at=?,
                        stage='Assessment confirmation interrupted three times. Resubmit the job.'
                        WHERE job=?""",
                        (time.time(), job),
                    )
                    db.execute("DELETE FROM pending_assessment_uploads WHERE job=?", (job,))
                    db.execute("DELETE FROM reel_checkpoints WHERE job=?", (job,))
                    continue
            stage = "Resuming saved assessment upload"
        else:
            value = 0 if row["operation"] == "highlight_reel" else row["done"]
            count = db.execute(
                """INSERT INTO interruptions VALUES (?,?,1) ON CONFLICT(job) DO UPDATE SET
                count=CASE WHEN checkpoint>=excluded.checkpoint THEN count+1 ELSE 1 END,
                checkpoint=max(checkpoint, excluded.checkpoint) RETURNING count""",
                (job, value),
            ).fetchone()[0]
            if count >= 3:
                db.execute(
                    """UPDATE jobs SET status='failed', finished_at=?,
                    stage='Repeated worker interruptions. Check the Mac and submit again.'
                    WHERE job=?""",
                    (time.time(), job),
                )
                db.execute("DELETE FROM reel_checkpoints WHERE job=?", (job,))
                continue
            stage = "Resuming on Mac"
        db.execute(
            "UPDATE jobs SET status='queued',stage=?,catalog_retry_at=? WHERE job=?",
            (stage, retry_at, job),
        )
    return links
