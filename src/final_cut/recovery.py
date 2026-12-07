"""Attribute an atomic local publication to its reel across a worker exit."""

import contextlib
import errno
import sqlite3
from collections.abc import Collection
from contextvars import ContextVar
from pathlib import Path

ARTIFACT_LINKS: ContextVar[Path | None] = ContextVar("reel_artifact_links", default=None)


def link_before_publication(phase: str, item: str, prepared: Path) -> None:
    directory = ARTIFACT_LINKS.get()
    if directory is None:
        return
    directory.mkdir(parents=True, exist_ok=True)
    link = directory / f"{phase}.{item}"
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
        link.unlink(missing_ok=True)
    for directory in {link.parent for link in links}:
        try:
            directory.rmdir()
        except OSError as exc:
            if exc.errno not in (errno.ENOTEMPTY, errno.ENOENT):
                raise


def reconcile_publications(db: sqlite3.Connection, state: Path) -> list[Path]:
    """Compare inodes before counting interruptions. Delete links only after the commit."""
    links = list((state / "reel-recovery").glob("*/*"))
    for link in links:
        phase, _, item = link.name.partition(".")
        job = link.parent.name
        row = db.execute(
            "SELECT grant_id FROM jobs WHERE job=? AND status IN ('queued','running')", (job,)
        ).fetchone()
        if row is None:
            continue
        project = state / row["grant_id"]
        if phase == "excerpts":
            destination = project / item / "range.json"
        elif phase == "original_digest":
            destination = project / "source-digests" / item
        elif phase in ("focus", "stability"):
            destination = project / "catalog-pending" / item
        else:
            continue
        # A link to the prepared inode prevents reuse and distinguishes another job's cache entry.
        with contextlib.suppress(FileNotFoundError):
            if link.samefile(destination):
                record_items(db, job, [(phase, item)])
    return links
