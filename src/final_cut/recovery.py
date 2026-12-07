"""Attribute an atomic local publication to its reel across a worker exit."""

import contextlib
import sqlite3
from collections.abc import Collection, Iterator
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


def _marker_paths(directory: Path, pattern: str) -> Iterator[Path]:
    # Leave markers in an unavailable folder for a later recovery pass.
    with contextlib.suppress(OSError):
        yield from directory.glob(pattern)


def reconcile_publications(db: sqlite3.Connection, state: Path) -> list[Path]:
    """Compare inodes before counting interruptions. Delete links only after the commit."""
    jobs = {
        row["job"]: (state / row["grant_id"], row["status"])
        for row in db.execute("SELECT job,grant_id,status FROM jobs")
    }
    markers = []
    # Read outstanding links from workers that used a dedicated recovery directory.
    for link in _marker_paths(state / "reel-recovery", "*/*"):
        phase, _, item = link.name.partition(".")
        markers.append((link, link.parent.name, phase, item))

    for project in {project for project, _ in jobs.values()}:
        for directory in set(_DIRECTORY.values()):
            for link in _marker_paths(project / directory, ".reel-work.*"):
                parts = link.name.split(".")
                if len(parts) == 5:
                    _, _, job, phase, item = parts
                    if phase in _DIRECTORY and link == ArtifactOwner(project, job).marker(
                        phase, item
                    ):
                        markers.append((link, job, phase, item))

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
            continue
        if published:
            record_items(db, job, [(phase, item)])
    return [link for link, _, _, _ in markers if link not in deferred]
