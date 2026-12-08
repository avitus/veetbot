"""Private, bounded reuse of decoded stills. Only grant-local copies have playback URLs."""

from __future__ import annotations

import hashlib
import io
import json
import math
import os
import re
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager, suppress
from pathlib import Path
from typing import Any, BinaryIO

from PIL import Image

MAX_SHEET_BYTES = 512 * 1024
# Change the namespace when frame selection, labeling, or sheet encoding changes.
_DATABASE = "still-samples-v1.sqlite3"
_HASH_SECONDS = 30.0
_HASH_SLOT = threading.Lock()


def recorded_digest(project: Path, cid: str) -> str | None:
    try:
        digest, _, _ = json.loads((project / "source-digests" / cid).read_bytes())
        if isinstance(digest, str) and re.fullmatch("[0-9a-f]{64}", digest):
            return digest
    except (OSError, TypeError, ValueError):
        pass
    return None


def source_digest(
    source: BinaryIO, check: Callable[[], None], *, latest: float = math.inf
) -> str | None:
    """A blocked drive may retain one private reader, never the scanner or its file offset."""
    check()
    deadline = min(time.monotonic() + _HASH_SECONDS, latest)
    if time.monotonic() >= deadline or not _HASH_SLOT.acquire(blocking=False):
        return None

    stopped = threading.Event()
    finished = threading.Event()
    result = None

    def read(fd: int) -> None:
        nonlocal result
        try:
            digest = hashlib.sha256()
            offset = 0
            while not stopped.is_set():
                block = os.pread(fd, 4 * 1024 * 1024, offset)
                if not block:
                    result = digest.hexdigest()
                    break
                digest.update(block)
                offset += len(block)
        except OSError:
            pass
        finally:
            os.close(fd)
            _HASH_SLOT.release()
            finished.set()

    try:
        fd = os.dup(source.fileno())
    except OSError:
        _HASH_SLOT.release()
        return None
    try:
        threading.Thread(target=read, args=(fd,), name="still-fingerprint", daemon=True).start()
    except RuntimeError:
        os.close(fd)
        _HASH_SLOT.release()
        return None
    try:
        while (remaining := deadline - time.monotonic()) > 0:
            check()
            if finished.wait(min(0.1, remaining)):
                check()
                return result if time.monotonic() < deadline else None
        return None
    finally:
        stopped.set()


def reuse_digest(
    db: sqlite3.Connection | None,
    project: Path,
    cid: str,
    source: BinaryIO,
    check: Callable[[], None],
    latest: float,
) -> str | None:
    if db is not None:
        with suppress(OSError):
            return recorded_digest(project, cid) or source_digest(source, check, latest=latest)
    return None


@contextmanager
def open_cache(state: Path) -> Iterator[sqlite3.Connection | None]:
    try:
        db = sqlite3.connect(state / _DATABASE, timeout=0)
    except sqlite3.Error:
        yield None
        return
    with closing(db):
        try:
            db.execute("""CREATE TABLE IF NOT EXISTS samples (
                digest TEXT PRIMARY KEY, metadata TEXT NOT NULL, jpeg BLOB NOT NULL,
                checksum BLOB NOT NULL, last_used INTEGER NOT NULL)""")
        except sqlite3.Error:
            yield None
            return
        yield db


def restore(
    db: sqlite3.Connection | None, digest: str | None, sheet: Path
) -> dict[str, Any] | None:
    if db is not None and digest is not None:
        with suppress(sqlite3.Error, OSError, ValueError):
            row = db.execute(
                """SELECT metadata,jpeg,checksum FROM samples WHERE digest=?
                   AND typeof(metadata)='text' AND typeof(jpeg)='blob' AND typeof(checksum)='blob'
                   AND length(jpeg) BETWEEN 1 AND ?""",
                (digest, MAX_SHEET_BYTES),
            ).fetchone()
            if row and hashlib.sha256(row[0].encode() + row[1]).digest() == row[2]:
                metadata: dict[str, Any] = json.loads(row[0])
                sheet.write_bytes(row[1])
                with suppress(sqlite3.Error), db:
                    db.execute(
                        "UPDATE samples SET last_used=? WHERE digest=?", (time.time_ns(), digest)
                    )
                return metadata
    return None


def remember(
    db: sqlite3.Connection | None,
    digest: str | None,
    row: dict[str, Any],
    sheet: Path,
    *,
    legacy: bool = False,
) -> None:
    from final_cut.editor import MAX_FOLDER_CLIPS

    if db is None or digest is None:
        return
    with suppress(sqlite3.Error, OSError, Image.DecompressionBombError), db:
        with sheet.open("rb") as stream:
            jpeg = stream.read(MAX_SHEET_BYTES + 1)
        if not 0 < len(jpeg) <= MAX_SHEET_BYTES:
            return
        if legacy:
            # A legacy report has no sheet checksum. Decode its bounded JPEG before adoption.
            count = len(row["source_frames"])
            columns = min(count, 4)
            with Image.open(io.BytesIO(jpeg), formats=["JPEG"]) as image:
                if image.size != (columns * 160, ((count + columns - 1) // columns) * 108):
                    return
                image.load()
        metadata = json.dumps(
            {k: row[k] for k in ("source_frames", "timestamps_us", "source_frame_count")}
        )
        checksum = hashlib.sha256(metadata.encode() + jpeg).digest()
        db.execute(
            "INSERT OR REPLACE INTO samples VALUES (?,?,?,?,?)",
            (digest, metadata, jpeg, checksum, time.time_ns()),
        )
        db.execute(
            "DELETE FROM samples WHERE digest IN (SELECT digest FROM samples "
            "ORDER BY last_used DESC LIMIT -1 OFFSET ?)",
            (MAX_FOLDER_CLIPS,),
        )
